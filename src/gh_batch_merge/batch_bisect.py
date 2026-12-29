"""Bisect-on-red helpers and CLI for user-level PR batch recovery."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from gh_batch_merge.paths import normalize_repo_path

if TYPE_CHECKING:
    from gh_batch_merge.user_batch import BatchState, CommandRunner, DockEntry

def _normalize_branch(branch: str) -> str:
    return branch.strip().removeprefix("origin/")


def _default_run(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str, str]:
    from gh_batch_merge import user_batch as ub

    return ub._default_run(cmd, cwd)


def select_bisect_subsets(members: Sequence[DockEntry]) -> tuple[list[DockEntry], list[DockEntry]]:
    if len(members) < 2:
        raise ValueError(f"bisect requires at least 2 batch members, got {len(members)}")
    midpoint = len(members) // 2
    return list(members[:midpoint]), list(members[midpoint:])


def identify_culprit_by_paths(
    members: Sequence[DockEntry],
    failing_paths: Sequence[str],
    member_changed_paths: Mapping[str, Sequence[str]],
) -> list[DockEntry]:
    failing = {norm for path in failing_paths if (norm := normalize_repo_path(path))}
    if not failing:
        return []
    changed_by_branch: dict[str, set[str]] = {}
    for branch, paths in member_changed_paths.items():
        key = _normalize_branch(branch)
        norm_paths = {norm for path in paths if (norm := normalize_repo_path(path))}
        changed_by_branch.setdefault(key, set()).update(norm_paths)
    return [
        member
        for member in members
        if changed_by_branch.get(_normalize_branch(member.branch), set()) & failing
    ]


def _find_culprit_pr(branch: str, repo_root: Path, run: CommandRunner) -> tuple[int | None, str]:
    from gh_batch_merge import user_batch as ub

    rc, prs, err = ub._gh_json(
        ["gh", "pr", "list", "--state", "all", "--head", branch, "--json", "number,state"],
        repo_root,
        run,
        [],
    )
    if rc != 0:
        return None, f"gh pr list --head {branch} failed: {err.strip()[:200]}"
    if not isinstance(prs, list):
        return None, ""
    candidates = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)]
    open_prs = [p for p in candidates if str(p.get("state") or "").upper() == "OPEN"]
    chosen = max(open_prs or candidates, key=lambda p: p["number"], default=None)
    return (int(chosen["number"]), "") if chosen is not None else (None, "")


def evict_member(
    state: BatchState,
    culprit_branch: str,
    *,
    repo_root: Path,
    dry_run: bool = False,
    now: datetime | None = None,
    run: CommandRunner = _default_run,
) -> dict[str, Any]:
    from gh_batch_merge import user_batch as ub

    active = state.active_batch
    if active is None:
        raise ValueError("no active batch to evict from")
    target = _normalize_branch(culprit_branch)
    if not target:
        raise ValueError("culprit branch must not be empty")
    evicted_entry = next((m for m in active.members if _normalize_branch(m.branch) == target), None)
    if evicted_entry is None:
        raise ValueError(f"branch {target!r} is not a member of active batch {active.branch}")
    remaining = [m for m in active.members if _normalize_branch(m.branch) != target]
    needs_resail = bool(remaining)
    result: dict[str, Any] = {
        "evicted": asdict(evicted_entry),
        "remaining_members": [asdict(m) for m in remaining],
        "needs_resail": needs_resail,
        "dry_run": dry_run,
        "label_error": "",
        "comment_error": "",
    }
    if dry_run:
        return result
    batch_branch = active.branch
    batch_pr = active.pr_number
    pr_number, lookup_error = _find_culprit_pr(target, repo_root, run)
    if lookup_error:
        result["label_error"] = lookup_error
        return result
    if remaining:
        active.members = remaining
    else:
        state.active_batch = None
    if pr_number is not None:
        result["label_error"] = ub._label_pr(pr_number, ub.LABEL_SAILED, False, repo_root, run)
        batch_ref = f"batch PR #{batch_pr}" if batch_pr else f"batch `{batch_branch}`"
        timestamp = (now or datetime.now(timezone.utc)).isoformat()
        label_note = (
            "The `batch-sailed` label could not be removed and needs manual cleanup."
            if result["label_error"]
            else "The `batch-sailed` label has been removed."
        )
        comment = (
            f"Evicted `{target}` from {batch_ref} at {timestamp} during bisect-on-red recovery. "
            f"{label_note} Fix the failure on this branch and re-enqueue it."
        )
        c_rc, _, c_err = run(["gh", "pr", "comment", str(pr_number), "--body", comment], repo_root)
        if c_rc != 0:
            result["comment_error"] = f"gh pr comment {pr_number} failed: {c_err.strip()[:200]}"
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh-batch-merge bisect",
        description="Bisect and evict culprit branches from a failing user batch.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_split = sub.add_parser("split", help="Split active batch members into two bisect subsets.")
    p_split.add_argument("--state-file", type=Path, required=True)
    p_split.add_argument("--user", default=None)

    p_culprits = sub.add_parser("culprits", help="Identify batch members touching failing paths.")
    p_culprits.add_argument("--state-file", type=Path, required=True)
    p_culprits.add_argument("--user", default=None)
    p_culprits.add_argument("--failing-path", action="append", default=[])
    p_culprits.add_argument("--changed-json", required=True, help="JSON mapping branch to changed paths.")

    p_evict = sub.add_parser("evict", help="Evict a culprit branch from the active batch.")
    p_evict.add_argument("--state-file", type=Path, required=True)
    p_evict.add_argument("--user", default=None)
    p_evict.add_argument("--repo-root", type=Path, default=Path("."))
    p_evict.add_argument("--dry-run", action="store_true")
    p_evict.add_argument("branch")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from gh_batch_merge import user_batch as ub

    args = build_parser().parse_args(argv)
    state = ub.load_state(args.state_file, user=ub.resolve_user(args.user))
    try:
        if args.action == "split":
            if state.active_batch is None:
                raise ValueError("no active batch to split")
            left, right = select_bisect_subsets(state.active_batch.members)
            payload: dict[str, Any] = {
                "left": [asdict(m) for m in left],
                "right": [asdict(m) for m in right],
            }
        elif args.action == "culprits":
            if state.active_batch is None:
                raise ValueError("no active batch to inspect")
            changed = json.loads(args.changed_json)
            if not isinstance(changed, Mapping):
                raise ValueError("--changed-json must decode to a JSON object")
            matches = identify_culprit_by_paths(state.active_batch.members, args.failing_path, changed)
            payload = {"culprits": [asdict(m) for m in matches]}
        else:
            payload = evict_member(state, args.branch, repo_root=args.repo_root, dry_run=args.dry_run)
            if not args.dry_run and not payload.get("label_error"):
                ub.save_state(args.state_file, state)
    except (ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
