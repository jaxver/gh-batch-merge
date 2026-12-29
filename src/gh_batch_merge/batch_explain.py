"""Explain why open PRs are not admitted to the user batch dock and why the batch is not sailing."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Sequence

from gh_batch_merge import user_batch

CommandRunner = Callable[[Sequence[str], Path | None], tuple[int, str, str]]
PR_VIEW_FIELDS = "number,headRefName,baseRefName,headRefOid,title,isDraft,labels,body,mergeable,statusCheckRollup,comments"


def _load_state(repo_root: Path, user: str, base: str | None, state_file: str | None, run: CommandRunner) -> user_batch.BatchState:
    path = user_batch.resolve_state_path(repo_root, user, Path(state_file) if state_file else None, run)
    return user_batch.load_state(path, user=user, base=base or user_batch.DEFAULT_BASE)


def _tracked(state: user_batch.BatchState | None) -> set[str]:
    if state is None:
        return set()
    tracked = {user_batch._normalize_branch(entry.branch) for entry in state.dock}
    if state.active_batch is not None:
        tracked.update(user_batch._normalize_branch(entry.branch) for entry in state.active_batch.members)
    return tracked


def _view_pr(repo_root: Path, ref: str, run: CommandRunner) -> dict[str, Any]:
    rc, payload, err = user_batch._gh_json(["gh", "pr", "view", ref, "--json", PR_VIEW_FIELDS], repo_root, run, None)
    if rc != 0 or not isinstance(payload, dict):
        raise RuntimeError(f"gh pr view {ref} failed: {err.strip() or 'empty response'}")
    return payload


def _resolve_ref(repo_root: Path, spec: str, run: CommandRunner) -> str:
    if spec.isdigit():
        return spec
    rc, payload, err = user_batch._gh_json(["gh", "pr", "list", "--state", "open", "--head", spec, "--json", "number", "--limit", "1"], repo_root, run, None)
    if rc != 0 or not isinstance(payload, list) or not payload:
        raise RuntimeError(f"no open PR found for {spec!r}: {err.strip() or 'no match'}")
    return str(payload[0]["number"])


def explain_pr(pr: dict[str, Any], state: user_batch.BatchState | None, run: CommandRunner, repo_root: Path) -> dict[str, Any]:
    head = str(pr.get("headRefOid") or "")
    labels = sorted(user_batch._labels_of(pr))
    tracked = _tracked(state)
    metadata_blocker = user_batch._pr_metadata_blockers(pr, tracked_branches=tracked)
    admission_blocker = user_batch._pr_admission_blockers(pr, tracked_branches=tracked)
    ocr_marker_ok, review_loop_ok, comment_blocker = user_batch._comment_review_blockers(pr, head_sha=head)
    latest_repair_state = user_batch.review_loop_state.latest_repair_state(pr.get("comments") or [], head)
    blocker = metadata_blocker or admission_blocker
    reason = blocker if blocker is not None else "eligible for batch admission"
    return {
        "pr": pr.get("number"),
        "branch": pr.get("headRefName"),
        "head": head,
        "labels": labels,
        "draft": bool(pr.get("isDraft")),
        "mergeable": pr.get("mergeable"),
        "tracked_in_batch": user_batch._normalize_branch(str(pr.get("headRefName") or "")) in tracked,
        "ocr_reviewed": ocr_marker_ok,
        "review_loop_ok": review_loop_ok,
        "latest_repair_state": latest_repair_state,
        "comment_blocker": comment_blocker,
        "metadata_blocker": metadata_blocker,
        "admission_blocker": admission_blocker,
        "blocker": blocker,
        "reason": reason,
        "eligible": blocker is None,
    }


def _merge_tree_status(repo_root: Path, base: str, branch: str, run: CommandRunner) -> dict[str, Any]:
    run(["git", "-C", str(repo_root), "fetch", "origin", base, branch], None)
    rc, out, err = run(["git", "-C", str(repo_root), "merge-tree", "--write-tree", "--no-messages", f"origin/{base}", f"origin/{branch}"], None)
    if rc == 0:
        return {"state": "clean", "detail": ""}
    detail = (out + err).strip()
    return {"state": "conflict" if rc == 1 else "unknown", "detail": detail[:400]}


def explain_dock(repo_root: Path, state: user_batch.BatchState, run: CommandRunner) -> dict[str, Any]:
    user_batch.prune_closed_dock_branches(state, repo_root=repo_root, run=run)
    decision = asdict(user_batch.evaluate_rule_b(state))
    branches = []
    for entry in state.dock:
        status = _merge_tree_status(repo_root, state.base, user_batch._normalize_branch(entry.branch), run)
        rc, sha_out, _ = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"origin/{user_batch._normalize_branch(entry.branch)}^{{commit}}"], None)
        current_sha = sha_out.strip() if rc == 0 else ""
        branches.append({
            "branch": entry.branch,
            "sha": entry.sha,
            "current_sha": current_sha,
            "stale_sha": bool(current_sha and current_sha != entry.sha),
            "title": entry.title,
            "enqueued_at": entry.enqueued_at,
            "merge_vs_base": status,
        })
    conflict_branches = [item["branch"] for item in branches if item["merge_vs_base"]["state"] == "conflict"]
    clean_branches = [item["branch"] for item in branches if item["merge_vs_base"]["state"] == "clean"]
    if state.active_batch is not None:
        sail_reason = f"active batch PR #{state.active_batch.pr_number} is still open; new branches wait on dock"
    elif not decision["should_sail"]:
        sail_reason = decision["reason"]
    elif not branches:
        sail_reason = "dock is empty"
    elif not clean_branches:
        sail_reason = "sail would fail: no docked branch merges cleanly into origin/" + state.base + f" (conflicts: {', '.join(conflict_branches)})"
    elif conflict_branches:
        sail_reason = "ready to sail; conflicting branches would be skipped: " + ", ".join(conflict_branches)
    else:
        sail_reason = "ready to sail: " + decision["reason"]
    return {
        "user": state.user,
        "base": state.base,
        "decision": decision,
        "active_batch": asdict(state.active_batch) if state.active_batch is not None else None,
        "dock": branches,
        "clean_branches": clean_branches,
        "conflict_branches": conflict_branches,
        "sail_blocked": state.active_batch is not None or not decision["should_sail"] or not branches or not clean_branches,
        "sail_reason": sail_reason,
    }


def explain(repo_root: Path, spec: str, *, user: str, base: str | None = None, state_file: str | None = None, run: CommandRunner = user_batch._default_run) -> dict[str, Any]:
    state = _load_state(repo_root, user, base, state_file, run)
    if not spec or spec in {"dock", "sail"}:
        return explain_dock(repo_root, state, run)
    refs: list[str] = []
    if spec == "all":
        rc, payload, err = user_batch._gh_json(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number"], repo_root, run, None)
        if rc != 0 or not isinstance(payload, list):
            raise RuntimeError(f"gh pr list failed: {err.strip() or 'empty response'}")
        refs = [str(item["number"]) for item in payload if isinstance(item, dict) and isinstance(item.get("number"), int)]
    else:
        for part in spec.replace(" ", ",").split(","):
            if part.strip():
                refs.append(_resolve_ref(repo_root, part.strip(), run))
    results = [explain_pr(_view_pr(repo_root, ref, run), state, run, repo_root) for ref in refs]
    return {"prs": results}


def format_text(payload: dict[str, Any]) -> str:
    if "prs" in payload:
        lines = []
        for item in payload["prs"]:
            lines.append(f"#{item['pr']} {item['branch']} head={item['head'][:10]} labels=[{','.join(item['labels'])}] mergeable={item['mergeable']} draft={item['draft']}")
            lines.append(f"  batched: {'yes' if item['tracked_in_batch'] else 'no'} — {item['reason']}")
            lines.append(f"  ocr-reviewed={item['ocr_reviewed']} review-loop={'ok' if item['review_loop_ok'] else 'NOT ok'} repair-state={item['latest_repair_state']}")
            if item["metadata_blocker"]:
                lines.append(f"  metadata blocker: {item['metadata_blocker']}")
            if item["admission_blocker"]:
                lines.append(f"  admission blocker: {item['admission_blocker']}")
            if item["comment_blocker"]:
                lines.append(f"  comment blocker: {item['comment_blocker']}")
        return "\n".join(lines) if lines else "No open PRs."
    lines = [
        f"Batch owner {payload['user']} base {payload['base']}: {'SAIL BLOCKED' if payload['sail_blocked'] else 'SAIL READY'} — {payload['sail_reason']}",
        f"Rule B decision: {'SAIL' if payload['decision']['should_sail'] else 'WAIT'} — {payload['decision']['reason']}",
    ]
    if payload["active_batch"]:
        lines.append(f"Active batch: #{payload['active_batch']['pr_number']} {payload['active_batch']['branch']}")
    else:
        lines.append("Active batch: none")
    for item in payload["dock"]:
        state = item["merge_vs_base"]["state"]
        stale = " stale-sha" if item["stale_sha"] else ""
        lines.append(f"Dock {item['branch']} ({item['sha'][:10]}{stale}): merge vs origin/{payload['base']}={state}")
        if item["merge_vs_base"]["detail"]:
            lines.append(f"  {item['merge_vs_base']['detail'].splitlines()[0]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Explain PR batch admission blockers and batch sail blockers.")
    parser.add_argument("prs", nargs="*", help="PR numbers or branch names; 'all' for every open PR; omit for dock/sail diagnosis")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--user", default=None)
    parser.add_argument("--base", default=None)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    spec = ",".join(args.prs)
    try:
        payload = explain(repo_root, spec, user=user_batch.resolve_user(args.user), base=args.base, state_file=args.state_file)
    except (RuntimeError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(payload, indent=2) if args.json else format_text(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
