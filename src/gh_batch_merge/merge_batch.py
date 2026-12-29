from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from gh_batch_merge import _pr_body as pr_body_lint
from gh_batch_merge import _scope as validation_scope
from gh_batch_merge import auto_merge as am
from gh_batch_merge.config import load_config

MODES, DEFAULT_MODE, OPENING_MODES = frozenset({"shadow", "canary", "all", "off"}), "shadow", frozenset({"canary", "all"})
DEFAULT_MAX_BATCH, HARD_MAX_BATCH, MIN_BATCH = 3, 5, 2
CANARY_LABEL, QUEUE_PREFIX, QUEUE_GC_HOURS, CANDIDATE_TTL_HOURS = "queue-canary", "queue/", 6, 6
RED_HEAVY_STATES, TRIVIAL_SEAMS = frozenset({"failure", "error"}), frozenset(load_config().trivial_seams)
CANDIDATE_MARKER = "<!-- merge-batch base={base} members={members} -->"
CANDIDATE_RE = re.compile(r"<!-- merge-batch base=([0-9a-f]{40}) members=([0-9]+:[0-9a-f]{40}(?:,[0-9]+:[0-9a-f]{40})*) -->")
NOTE_MARKER = "<!-- merge-batch-note {key} -->"
BOT_IDENTITY = {"GIT_COMMITTER_NAME": "merge-batch", "GIT_COMMITTER_EMAIL": "merge-batch@localhost"}

def resolve_mode(env_value: str | None, cli_value: str | None = None) -> str:
    val = cli_value if cli_value is not None else (DEFAULT_MODE if env_value is None else env_value)
    return val if val in MODES else "off"

def resolve_max_batch(value: int | str | None) -> int:
    try:
        number = int(value) if value is not None else DEFAULT_MAX_BATCH
    except (TypeError, ValueError):
        return DEFAULT_MAX_BATCH
    return max(MIN_BATCH, min(HARD_MAX_BATCH, number))

@dataclass(frozen=True)
class Unit:
    number: int; head_sha: str; title: str; labels: tuple[str, ...]; action: am.Action; files: tuple[str, ...]; stacked: bool = False; heavy_pending: bool = True

@dataclass(frozen=True)
class Member:
    number: int; head_sha: str; title: str; files: tuple[str, ...]; seams: frozenset[str]

@dataclass
class Exclusion:
    number: int; reason: str

@dataclass
class Build:
    candidate_sha: str; tree_sha: str; included: list[Member]; conflicts: list[Exclusion]

def scope_for(files: Sequence[str]) -> Mapping[str, Any]:
    return validation_scope.select_scope(list(files), pull_request=True)

def seams_of(files: Sequence[str]) -> frozenset[str] | None:
    if not files or any(not validation_scope._is_known_scope_path(f) for f in files):
        return None
    scope = scope_for(files)
    return frozenset(({f"gate:{g}" for g in scope.get("selected_gates", ())} | {f"suite:{s}" for s in scope.get("candidate_suites", ())}) - TRIVIAL_SEAMS)

def _conflict(files: Sequence[str], seams: frozenset[str], members: Sequence[Member]) -> str | None:
    for other in members:
        if shared_files := set(files) & set(other.files):
            return f"file overlap with #{other.number}: {sorted(shared_files)[0]}"
        if shared := seams & other.seams:
            return f"shared seam with #{other.number}: {sorted(shared)[0]}"
    return None

def _ineligible(unit: Unit) -> str | None:
    if unit.action.kind != "merge":
        return f"decide: {unit.action.kind} ({unit.action.reason})"
    if am.SOLO_LABEL in unit.labels:
        return "labelled queue-solo: validates alone"
    if unit.stacked:
        return "stack member: stacks are not batched in v1"
    return "heavy validation already green: lands alone" if not unit.heavy_pending else None

def select_batch(units: Iterable[Unit], *, max_batch: int, canary: bool = False) -> tuple[list[Member], list[Exclusion]]:
    members: list[Member] = []
    excluded: list[Exclusion] = []
    for unit in sorted(units, key=lambda u: u.number):
        if canary and CANARY_LABEL not in unit.labels:
            continue
        reason = _ineligible(unit)
        if reason:
            excluded.append(Exclusion(unit.number, reason))
            continue
        seams = seams_of(unit.files)
        if seams is None:
            excluded.append(Exclusion(unit.number, "unknown scope path"))
            continue
        if len(members) >= max_batch:
            excluded.append(Exclusion(unit.number, f"batch full (max {max_batch})"))
            continue
        clash = _conflict(unit.files, seams, members)
        if clash:
            excluded.append(Exclusion(unit.number, clash))
            continue
        members.append(Member(unit.number, unit.head_sha, unit.title, unit.files, seams))
    return members, excluded

def batch_id_for(base_sha: str, members: Sequence[Member]) -> str:
    return f"mb-{hashlib.sha256('|'.join([base_sha, *(f'{m.number}:{m.head_sha}' for m in members)]).encode()).hexdigest()[:12]}"

def _git(repo_dir: str, args: Sequence[str], env: Mapping[str, str] | None = None) -> tuple[int, str]:
    proc = subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True, check=False, env={**os.environ, **(env or {})}, timeout=300)
    return proc.returncode, (proc.stdout + proc.stderr).strip()

def _git_ok(repo_dir: str, args: Sequence[str], env: Mapping[str, str] | None = None) -> str:
    rc, out = _git(repo_dir, args, env)
    if rc != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {out}")
    return out.strip()

def remote_main(repo_dir: str) -> str:
    return _git_ok(repo_dir, ["ls-remote", "origin", "refs/heads/main"]).split()[0]

def fetch_pr_head(repo_dir: str, number: int) -> str:
    _git_ok(repo_dir, ["fetch", "--no-tags", "origin", f"+refs/pull/{number}/head:refs/merge-batch/pr/{number}"])
    return _git_ok(repo_dir, ["rev-parse", f"refs/merge-batch/pr/{number}"])

def build_candidate(repo_dir: str, base_sha: str, members: Sequence[Member]) -> Build:
    current, included, conflicts = base_sha, [], []
    for member in members:
        if (head := fetch_pr_head(repo_dir, member.number)) != member.head_sha:
            conflicts.append(Exclusion(member.number, f"head moved during build: {head[:7]}"))
            continue
        merge_base = _git_ok(repo_dir, ["merge-base", base_sha, head])
        rc, out = _git(repo_dir, ["merge-tree", "--write-tree", f"--merge-base={merge_base}", current, head])
        if rc != 0:
            conflicts.append(Exclusion(member.number, "merge conflict against batch candidate"))
            continue
        author_name, _, author_email = _git_ok(repo_dir, ["log", "-1", "--format=%an%x09%ae", head]).partition("\t")
        current = _git_ok(repo_dir, ["commit-tree", out.splitlines()[0].strip(), "-p", current, "-m", f"{member.title} (#{member.number})"], {**BOT_IDENTITY, "GIT_AUTHOR_NAME": author_name, "GIT_AUTHOR_EMAIL": author_email})
        included.append(member)
    return Build(current, _git_ok(repo_dir, ["rev-parse", f"{current}^{{tree}}"]), included, conflicts) if included else Build("", "", [], conflicts)

def candidate_body(base_sha: str, members: Sequence[Member]) -> str:
    sections = {
        "What changed": f"Combines {len(members)} independent merge-ready PRs into one candidate on main {base_sha[:7]}: {'; '.join(f'#{m.number} {m.title}' for m in members)}.",
        "Why": "Heavy validation runs once for the combined tree instead of once per PR.",
        "Decisions": "none: the members are file-disjoint with no shared validation seam, and `gh-batch-merge merge-batch` builds the candidate.",
        "Affected behaviour": "none: the diff is the union of the member diffs.",
        "Verification": "The required tier-0 and heavy checks run on this PR as on any PR; the members passed `auto_merge` with only the heavy check deferred.",
        "Not verified / risks": "A failed candidate closes and its members validate alone, at the cost of one extra validation.",
        "Refs": ", ".join(f"#{m.number}" for m in members),
    }
    return pr_body_lint.render_body(sections, paths=()) + "\n" + CANDIDATE_MARKER.format(base=base_sha, members=",".join(f"{m.number}:{m.head_sha}" for m in members)) + "\n"

def _api(gh: am.GhRunner, method: str, path: str, **fields: str) -> Any:
    args = ["api", "-X", method, path] + [item for k, v in fields.items() for item in ("-f", f"{k}={v}")]
    out = gh(args)
    return json.loads(out) if out.strip() else {}

def _label(gh: am.GhRunner, repo: str, number: int, name: str, add: bool) -> None:
    try:
        gh(["api", "-X", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={name}"] if add else ["api", "-X", "DELETE", f"repos/{repo}/issues/{number}/labels/{name}"])
    except am.GhError:
        if add:
            raise

def _note_once(gh: am.GhRunner, repo: str, number: int, key: str, text: str) -> bool:
    marker = NOTE_MARKER.format(key=key)
    if any(marker in str(c.get("body") or "") for c in am._flatten(gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100"]))):
        return False
    _api(gh, "POST", f"repos/{repo}/issues/{number}/comments", body=f"{marker}\n{text}")
    return True

def open_candidate(repo_dir: str, repo: str, gh: am.GhRunner, base_sha: str, build: Build) -> int:
    members = build.included
    files = sorted({f for m in members for f in m.files})
    body = candidate_body(base_sha, members)
    problems = pr_body_lint.lint(body, files, [], None)
    if problems:
        raise RuntimeError("candidate body fails lint: " + "; ".join(problems))
    branch = f"{QUEUE_PREFIX}{batch_id_for(base_sha, members)}"
    _git_ok(repo_dir, ["push", "origin", f"{build.candidate_sha}:refs/heads/{branch}"])
    title = "merge batch: " + " ".join(f"#{m.number}" for m in members)
    number = int(_api(gh, "POST", f"repos/{repo}/pulls", title=title, head=branch, base="main", body=body)["number"])
    for member in members:
        _label(gh, repo, member.number, am.BATCHED_LABEL, True)
        _note_once(gh, repo, member.number, f"batched-{number}", f"Batched into #{number}: heavy validation runs there once for the whole batch. This PR lands when #{number} lands.")
    gh(["workflow", "run", am.OCR_WORKFLOW, "--repo", repo, "-f", f"pr_number={number}"])
    return number

def load_hints(path: str | None) -> dict[int, tuple[str, str, str]]:
    if not path:
        return {}
    try:
        return {int(r["number"]): (str(r["head"]), str(r["action"]), str(r["reason"])) for r in json.loads(Path(path).read_text(encoding="utf-8")).get("prs", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}

def _already_decided(hint: tuple[str, str, str] | None, head: str, stacked: bool) -> am.Action | None:
    if hint is None or stacked or hint[0] != head:
        return None
    _, action, reason = hint
    if action == "merge" or reason.startswith(("heavy-validation not success", "error")):
        return None
    return am.Action(action, reason, 0)

def collect_units(gh: am.GhRunner, repo: str, hints: dict[int, tuple[str, str, str]] | None = None) -> list[Unit]:
    units: list[Unit] = []
    for item, layers in am.load_units(gh, repo):
        if str((item.get("head") or {}).get("ref", "")).startswith(QUEUE_PREFIX):
            continue
        number = int(item["number"])
        labels = tuple(str(lb["name"]) for lb in item.get("labels", []))
        decided = _already_decided((hints or {}).get(number), str(item["head"]["sha"]), bool(layers))
        if decided is not None:
            units.append(Unit(number, str(item["head"]["sha"]), str(item.get("title", "")), labels, am.Action(decided.kind, decided.reason, number), (), False, True))
            continue
        snap = am.build_snapshot(gh, repo, item, layers)
        action = am.decide(snap, defer_heavy=True)
        files = tuple(am._filenames(gh, f"repos/{repo}/pulls/{number}/files")) if action.kind == "merge" else ()
        units.append(Unit(number, str(item["head"]["sha"]), str(item.get("title", "")), labels, action, files, bool(layers), snap.pr.heavy_state != "success"))
    return units

def candidate_verdict(gh: am.GhRunner, repo: str, item: Mapping[str, Any]) -> str:
    snap = am.build_snapshot(gh, repo, dict(item), [])
    action = am.decide(snap)
    if action.reason.startswith("tier-0 red") or snap.pr.heavy_state in RED_HEAVY_STATES:
        return f"red: {action.reason if action.reason.startswith('tier-0 red') else 'heavy-validation ' + str(snap.pr.heavy_state)}"
    return "pending"

Evaluate = Callable[[am.GhRunner, str, Mapping[str, Any]], str]

def find_candidates(gh: am.GhRunner, repo: str) -> list[tuple[dict[str, Any], dict[int, str], str]]:
    found = []
    for item in am._flatten(gh(["api", f"repos/{repo}/pulls?state=all&per_page=50&sort=created&direction=desc"])):
        if str((item.get("head") or {}).get("ref", "")).startswith(QUEUE_PREFIX) and (match := CANDIDATE_RE.search(str(item.get("body") or ""))):
            found.append((item, {int(p.split(":")[0]): p.split(":")[1] for p in match.group(2).split(",")}, match.group(1)))
    return found

def _drop_branch(repo_dir: str, item: Mapping[str, Any]) -> None:
    _git(repo_dir, ["push", "origin", f":refs/heads/{item['head']['ref']}"])

def _end_candidate(repo_dir: str, repo: str, gh: am.GhRunner, item: Mapping[str, Any], note: str) -> None:
    _note_once(gh, repo, int(item["number"]), "closed", note)
    _api(gh, "PATCH", f"repos/{repo}/pulls/{int(item['number'])}", state="closed")
    _drop_branch(repo_dir, item)

def reconcile(repo_dir: str, repo: str, gh: am.GhRunner, now: float, evaluate: Evaluate = candidate_verdict) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item, members, _base in find_candidates(gh, repo):
        number = int(item["number"])
        current: dict[int, dict[str, Any]] = {}
        for member_number in members:
            pr = json.loads(gh(["api", f"repos/{repo}/pulls/{member_number}"]))
            if pr.get("state") == "open" and am.BATCHED_LABEL in {str(lb["name"]) for lb in pr.get("labels", [])}:
                current[member_number] = pr
        if item.get("merged_at"):
            for member_number, pr in current.items():
                if str(pr["head"]["sha"]) == members[member_number]:
                    _note_once(gh, repo, member_number, f"landed-{number}", f"Landed on main through #{number}.")
                    _api(gh, "PATCH", f"repos/{repo}/pulls/{member_number}", state="closed")
                    _label(gh, repo, member_number, am.BATCHED_LABEL, False)
                    events.append({"candidate": number, "member": member_number, "event": "landed"})
                else:
                    _label(gh, repo, member_number, am.BATCHED_LABEL, False)
                    _note_once(gh, repo, member_number, f"moved-{number}", f"#{number} landed an older head of this PR. The newer commits are not on main; this PR stays open to carry them.")
                    events.append({"candidate": number, "member": member_number, "event": "landed-older-head"})
            continue
        if item.get("state") != "open":
            for member_number in current:
                _label(gh, repo, member_number, am.BATCHED_LABEL, False)
                _label(gh, repo, member_number, am.SOLO_LABEL, True)
                _note_once(gh, repo, member_number, f"closed-{number}", f"Batch #{number} closed without landing. This PR validates alone from now on.")
                events.append({"candidate": number, "member": member_number, "event": "failed-closed"})
            continue
        created = calendar.timegm(time.strptime(str(item["created_at"]), "%Y-%m-%dT%H:%M:%SZ"))
        moved = [n for n, h in members.items() if n not in current or str(current[n]["head"]["sha"]) != h]
        if moved or now - created >= CANDIDATE_TTL_HOURS * 3600:
            reason = f"member changed or left the queue: {', '.join('#' + str(n) for n in moved)}" if moved else "candidate exceeded its time limit"
            _end_candidate(repo_dir, repo, gh, item, f"Abandoned: {reason}. Members return to the normal queue.")
            for member_number in current:
                _label(gh, repo, member_number, am.BATCHED_LABEL, False)
            events.append({"candidate": number, "event": "abandoned", "reason": reason})
            continue
        verdict = evaluate(gh, repo, item)
        if verdict.startswith("red"):
            _end_candidate(repo_dir, repo, gh, item, f"Closed: {verdict}. Members validate alone.")
            for member_number in current:
                _label(gh, repo, member_number, am.BATCHED_LABEL, False)
                _label(gh, repo, member_number, am.SOLO_LABEL, True)
                _note_once(gh, repo, member_number, f"failed-{number}", f"Batch #{number} failed ({verdict}). This PR validates alone from now on; see #{number} for the failing checks.")
            events.append({"candidate": number, "event": "failed", "reason": verdict})
            continue
        events.append({"candidate": number, "event": "open"})
    return events

def gc_queue_refs(repo_dir: str, repo: str, gh: am.GhRunner, now: float, max_age_hours: float = QUEUE_GC_HOURS) -> list[str]:
    removed: list[str] = []
    open_branches = {str(i["head"]["ref"]) for i, _m, _b in find_candidates(gh, repo) if i.get("state") == "open"}
    for line in _git_ok(repo_dir, ["ls-remote", "origin", f"refs/heads/{QUEUE_PREFIX}*"]).splitlines():
        sha, name = line.split()[0], line.split()[1].removeprefix("refs/heads/")
        if name not in open_branches and now - calendar.timegm(time.strptime(json.loads(gh(["api", f"repos/{repo}/commits/{sha}"]))["commit"]["committer"]["date"], "%Y-%m-%dT%H:%M:%SZ")) >= max_age_hours * 3600:
            _git(repo_dir, ["push", "origin", f":refs/heads/{name}"])
            removed.append(name)
    return removed

def run(*, mode: str, repo: str, repo_dir: str, gh: am.GhRunner, max_batch: int, now: float | None = None, evaluate: Evaluate = candidate_verdict, drain: bool = True, hints: dict[int, tuple[str, str, str]] | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    report: dict[str, Any] = {"mode": mode}
    if drain:
        report["events"] = (events := reconcile(repo_dir, repo, gh, now, evaluate))
        if mode in OPENING_MODES and any(e["event"] == "open" for e in events):
            return {**report, "phase": "candidate-open"}
    if mode == "off":
        return {**report, "phase": "off"}
    report["base"] = (base_sha := remote_main(repo_dir))
    members, excluded = select_batch(collect_units(gh, repo, hints), max_batch=max_batch, canary=mode == "canary")
    report.update({"excluded": [e.__dict__ for e in excluded], "members": [m.number for m in members]})
    if len(members) < MIN_BATCH:
        return {**report, "phase": "too-few"}
    build = build_candidate(repo_dir, base_sha, members)
    report.update({"candidate": build.candidate_sha, "tree": build.tree_sha, "build_conflicts": [e.__dict__ for e in build.conflicts]})
    if len(build.included) < MIN_BATCH:
        return {**report, "phase": "too-few-after-build"}
    report["predicted_validation_runs_saved"] = len(build.included) - 1
    if mode == "shadow":
        return {**report, "phase": "shadow"}
    report.update({"candidate_pr": open_candidate(repo_dir, repo, gh, base_sha, build), "phase": "candidate-opened", "gc": gc_queue_refs(repo_dir, repo, gh, now)})
    return report

def main(argv: Sequence[str] | None = None, gh: am.GhRunner = am.run_gh) -> int:
    parser = argparse.ArgumentParser(prog="merge_batch")
    for flag, default in (("--repo", os.environ.get("GITHUB_REPOSITORY", "")), ("--repo-dir", "."), ("--mode", None), ("--state-file", None), ("--max-batch", None)):
        parser.add_argument(flag, default=default)
    parser.add_argument("--dry-run", action="store_true"); parser.add_argument("--json-line", action="store_true")
    args = parser.parse_args(argv)
    mode = "shadow" if args.dry_run and resolve_mode(os.environ.get("MERGE_BATCH_MODE"), args.mode) != "off" else resolve_mode(os.environ.get("MERGE_BATCH_MODE"), args.mode)
    if not args.repo:
        print(json.dumps({"error": "--repo or GITHUB_REPOSITORY required"}))
        return 2
    try:
        report = run(mode=mode, repo=args.repo, repo_dir=args.repo_dir, gh=gh, max_batch=resolve_max_batch(args.max_batch or os.environ.get("MERGE_BATCH_MAX")), drain=not args.dry_run, hints=load_hints(args.state_file))
    except (am.GhError, RuntimeError) as error:
        print(json.dumps({"merge_batch": {"mode": mode, "phase": "error", "error": str(error)[:300]}}, sort_keys=True))
        return 0
    print(json.dumps({"merge_batch": report}, sort_keys=True, default=str) if args.json_line else json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0

if __name__ == "__main__":
    sys.exit(main())
