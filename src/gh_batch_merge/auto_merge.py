"""Auto-merge gate for green PRs."""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gh_batch_merge import _gh_conditional as gh_conditional
from gh_batch_merge import _pr_graphql as pr_graphql
from gh_batch_merge import merge_lock
from gh_batch_merge._gh_json import json_docs as _json_docs
from gh_batch_merge._gh_json import paged_items
from gh_batch_merge._gh_json import same_sha as _sha_matches
from gh_batch_merge._pr_report import BOT_LOGINS, MARKER_RE
from gh_batch_merge._scope import ScopeError, select_scope
from gh_batch_merge._tier0 import expected_identities, resolve_verdict
from gh_batch_merge._tier0 import is_tier0 as is_tier0
from gh_batch_merge.config import Config, load_config
from gh_batch_merge.heavy_admission import BATCHED_LABEL, DEFERRAL_MARKER
from gh_batch_merge.ocr_findings import has_repair_report_hold, unconsumed_post_repair_findings
from gh_batch_merge.review_admission_controller import can_merge_head
from gh_batch_merge.review_loop_state import latest_repair_state

_CFG = load_config()
OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
ADVISORY_CHECKS = frozenset(_CFG.advisory_checks)
FOCUSED_CHECK, FOCUSED_WORKFLOW, HEAVY_CONTEXT = _CFG.focused_check, _CFG.focused_workflow, _CFG.heavy_context
HOLD_LABELS = frozenset({"hold", "do-not-merge"})
SOLO_LABEL, BATCH_LABEL, BATCH_QUEUED_LABEL, BATCH_SAILED_LABEL, BATCH_SOLO_LABEL = "queue-solo", "batch", "batch-queued", "batch-sailed", "batch-solo"
BATCH_MEMBER_LABELS, MERGEABLE_BATCH_LABELS = frozenset({BATCHED_LABEL, BATCH_QUEUED_LABEL, BATCH_SAILED_LABEL}), frozenset({BATCH_LABEL, BATCH_SOLO_LABEL})
APPROVED_HEAVY_LABEL, APPROVED_OCR_WAIVER_LABEL, OPT_OUT_MARKER = "held-heavy-approved", "ocr-waived", "<!-- no-auto-merge -->"
OCR_WORKFLOW, LOOP_WORKFLOW, BOT_LOGIN, RESTACK_MARKER = _CFG.ocr_workflow, _CFG.repair_workflow, _CFG.default_bot_login, "<!-- auto-merge-restack-conflict -->"
ACTIVE_RUN_STATUSES, PR_GATE_EVENTS = frozenset({"queued", "in_progress", "waiting", "requested", "pending"}), frozenset({"", "pull_request"})
OCR_STATE_RE, LANDING_KINDS = re.compile(r'"last_reviewed_head":"([0-9a-f]{40})"'), frozenset({"merge", "merge-stack"})
SUMMARY_MARKER, SUMMARY_OFF = "<!-- ci-merge-status", "off"
PROTECTED_PATH_APPROVED_LABEL = "protected-path-approved"
MAIN_RED_OVERRIDE_LABEL = "main-red-override"
BOT_PR_LABELS = frozenset({"automation"})
CORE_MAIN_WORKFLOWS = frozenset(_CFG.core_main_workflows)
LANE_C_PROTECTED_PREFIXES = _CFG.sensitive_exact_paths
LANE_C_AUTH_MIGRATION_RE = re.compile("|".join(f"(?:{p})" for p in _CFG.sensitive_path_patterns)) if _CFG.sensitive_path_patterns else re.compile(r"(?!x)x")
@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str
    conclusion: str | None
    started_at: str = ""
    event: str = "pull_request"
    run_id: int = 0
    workflow: str = ""
    run_attempt: int = 0
    check_id: int = 0
    pull_requests: tuple[int, ...] = ()
    completed_at: str = ""
    html_url: str = ""
    run_started_at: str = ""
@dataclass(frozen=True)
class PrState:
    number: int
    head_sha: str
    base_ref: str
    branch: str = ""
    cross_repo: bool = False
    draft: bool = False
    labels: tuple[str, ...] = ()
    body: str = ""
    mergeable: str = "UNKNOWN"
    check_runs: tuple[CheckRun, ...] = ()
    heavy_state: str | None = None
    active_review: bool = False
    ocr_reviewed_head: str = ""
    ocr_deferred: bool = False
    loop_success: bool = False
    required_checks: tuple[tuple[str, str], ...] = ()
    required_error: str = ""
    report_head: str = ""
    scope_jobs: tuple[tuple[str, bool, str], ...] = ()
    unconsumed_ocr_ids: tuple[str, ...] = ()
    repair_report_hold: bool = False
    protected_paths: tuple[str, ...] = ()
    is_bot_pr: bool = False
    main_red: bool = False
@dataclass(frozen=True)
class Snapshot:
    pr: PrState
    layers: tuple[PrState, ...] = ()
    restack_needed: bool = False
    restack_pair: tuple[PrState, PrState] | None = None
@dataclass(frozen=True)
class Action:
    kind: str
    reason: str
    pr: int
    head_sha: str = ""
class GhError(RuntimeError):
    pass
GhRunner = Callable[[Sequence[str]], str]
GitRunner = Callable[[Sequence[str], "str | None"], tuple[int, str]]
def _skip_reason(pr: PrState, stacked: bool) -> str | None:
    return "cross-repo PR" if pr.cross_repo else ("draft" if pr.draft else (f"base not main ({pr.base_ref})" if pr.base_ref != "main" and not stacked else None))
def _hold_marker(pr: PrState) -> str | None:
    if BATCH_MEMBER_LABELS.intersection(pr.labels): return "batched into a merge candidate"
    if labels := sorted(HOLD_LABELS.intersection(pr.labels)): return f"hold label ({', '.join(labels)})"
    if "do not merge" in pr.body.casefold() or OPT_OUT_MARKER in pr.body: return "opt-out in body"
    if os.environ.get("AUTOMERGE_REQUIRE_BATCH", "on").strip().casefold() != "off" and not MERGEABLE_BATCH_LABELS.intersection(pr.labels): return "awaiting batch admission (requires batch or batch-solo label)"
    return None
def _latest_per_name(checks: Sequence[CheckRun]) -> list[CheckRun]:
    newest: dict[tuple[str, str], CheckRun] = {}
    for c in checks:
        key = (c.workflow, c.name)
        if (cur := newest.get(key)) is None or (c.run_id, c.run_attempt, c.check_id, c.started_at) >= (cur.run_id, cur.run_attempt, cur.check_id, cur.started_at):
            newest[key] = c
    return list(newest.values())
def _expected_checks(pr: PrState) -> tuple[tuple[str, str], ...]:
    return tuple(dict.fromkeys((*pr.required_checks, (FOCUSED_WORKFLOW, FOCUSED_CHECK))))
def _proven_latest(pr: PrState) -> dict[tuple[str, str], CheckRun]:
    return {(c.workflow, c.name): c for c in _latest_per_name([c for c in pr.check_runs if bool(c.workflow) and c.event == "pull_request" and pr.number in c.pull_requests])}
def classify_protected_paths(files: Sequence[str]) -> tuple[str, ...]:
    matched: list[str] = []
    for raw in files:
        path = str(raw).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        is_match = any(
            path.startswith(prefix) if prefix.endswith("/") else path == prefix
            for prefix in LANE_C_PROTECTED_PREFIXES
        ) or bool(LANE_C_AUTH_MIGRATION_RE.search(path))
        if is_match and path not in matched:
            matched.append(path)
    return tuple(matched)
def is_main_red(gh: GhRunner, repo: str) -> bool:
    try:
        raw = gh(["api", f"repos/{repo}/actions/runs?branch=main&event=push&per_page=10"])
        payload = json.loads(raw) if raw.strip() else {}
    except (GhError, OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(payload, Mapping):
        return False
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        return False
    core_completed = [
        r for r in runs
        if isinstance(r, Mapping)
        and str(r.get("name") or "") in CORE_MAIN_WORKFLOWS
        and str(r.get("status") or "") == "completed"
        and str(r.get("head_sha") or "").strip()
    ]
    if not core_completed:
        return False
    def _run_sort_key(run: Mapping[str, Any]) -> tuple[str, str, int, int]:
        return (
            str(run.get("created_at") or ""),
            str(run.get("run_started_at") or ""),
            int(run.get("id") or 0),
            int(run.get("run_attempt") or 0),
        )
    newest_sha = str(max(core_completed, key=_run_sort_key).get("head_sha") or "").strip()
    latest_by_workflow: dict[str, Mapping[str, Any]] = {}
    for run in core_completed:
        if str(run.get("head_sha") or "").strip() != newest_sha:
            continue
        wf = str(run.get("name") or "")
        existing = latest_by_workflow.get(wf)
        if existing is None or _run_sort_key(run) > _run_sort_key(existing):
            latest_by_workflow[wf] = run
    return any(str(run.get("conclusion") or "") in {"failure", "timed_out"} for run in latest_by_workflow.values())
def _gate_reason(pr: PrState, defer_heavy: bool = False) -> str | None:
    if pr.main_red and MAIN_RED_OVERRIDE_LABEL not in pr.labels: return "main branch is red (add main-red-override label to bypass)"
    if pr.is_bot_pr and pr.protected_paths and PROTECTED_PATH_APPROVED_LABEL not in pr.labels: return f"bot PR touches protected paths (requires {PROTECTED_PATH_APPROVED_LABEL}): {', '.join(pr.protected_paths[:3])}"
    if pr.required_error: return "required evidence unknown: " + pr.required_error
    if not pr.check_runs: return "tier-0 missing"
    expected = _expected_checks(pr)
    checks = [{"name": c.name, "status": c.status, "conclusion": c.conclusion, "workflow": c.workflow, "event": c.event, "head_sha": pr.head_sha, "run_id": c.run_id, "run_attempt": c.run_attempt, "id": c.check_id, "pull_requests": c.pull_requests} for c in pr.check_runs]
    verdict = resolve_verdict(evaluated_sha=pr.head_sha, expected=expected, check_runs=checks, pr_number=pr.number)
    if verdict.missing: return "required check missing: " + ", ".join(f"{wf}: {n}" for wf, n in expected if n in verdict.missing)
    if verdict.state == "red": return "tier-0 red: " + ", ".join(ref["name"] for ref in verdict.red)
    if verdict.state == "blocked": return "tier-0 blocked: " + ", ".join(ref["name"] for ref in verdict.blocked)
    if verdict.state != "green":
        proven = {(c.workflow, c.name): c for c in _latest_per_name([c for c in pr.check_runs if bool(c.workflow) and c.event == "pull_request" and pr.number in c.pull_requests])}
        if running := [c.name for k in expected if (c := proven.get(k)) is not None and c.status != "completed"]: return "tier-0 running: " + ", ".join(running)
        skipped = [c.name for k in expected if (c := proven.get(k)) is not None and c.conclusion == "skipped"]
        return "required check skipped: " + ", ".join(skipped) if skipped else "required evidence indeterminate"
    proven_blocking = {name: c for (_, name), c in _proven_latest(pr).items() if name not in ADVISORY_CHECKS}
    if running := sorted(name for name, c in proven_blocking.items() if c.status != "completed"): return "blocking check running: " + ", ".join(running)
    if failed := sorted(f"{name} ({c.conclusion})" for name, c in proven_blocking.items() if c.conclusion not in OK_CONCLUSIONS): return "blocking check failed: " + ", ".join(failed)
    if not defer_heavy and pr.heavy_state != "success" and APPROVED_HEAVY_LABEL not in pr.labels: return "heavy-validation not success"
    if pr.active_review: return "active review run on head"
    if BATCH_LABEL not in pr.labels:
        if pr.ocr_deferred: return "ocr-review deferred for head"
        if not pr.ocr_reviewed_head and APPROVED_OCR_WAIVER_LABEL not in pr.labels: return "ocr-review not covered"
        if pr.repair_report_hold and APPROVED_OCR_WAIVER_LABEL not in pr.labels: return "repair report incomplete (missing OCR dispositions)"
        if pr.unconsumed_ocr_ids and APPROVED_OCR_WAIVER_LABEL not in pr.labels: return f"unconsumed post-repair OCR findings ({len(pr.unconsumed_ocr_ids)}: {', '.join(pr.unconsumed_ocr_ids[:3])})"
        if not pr.loop_success: return "review-loop not covered"
    return f"not MERGEABLE ({pr.mergeable})" if pr.mergeable != "MERGEABLE" else None
def _units(snap: Snapshot) -> tuple[PrState, ...]:
    return (*snap.layers, snap.pr)
def _prefixed_units(snap: Snapshot) -> list[tuple[str, PrState]]:
    return [("" if u is snap.pr else f"layer #{u.number}: ", u) for u in (*snap.layers, snap.pr)]
def _listed_action(snap: Snapshot) -> Action | None:
    pr, stacked = snap.pr, bool(snap.layers)
    for prefix, unit in _prefixed_units(snap):
        if skip := _skip_reason(unit, stacked): return Action("skip", prefix + skip, pr.number)
    for prefix, unit in _prefixed_units(snap):
        if hold := _hold_marker(unit): return Action("hold", prefix + hold, pr.number)
    return None
def decide(snap: Snapshot, defer_heavy: bool = False) -> Action:
    """Eligibility, merge rule, update-branch, and stack decisions. Pure."""
    listed = _listed_action(snap)
    if listed is not None:
        return listed
    pr = snap.pr
    stacked = bool(snap.layers)
    if snap.restack_needed and stacked:
        return Action("restack", "lower layer carries bot commit upper lacks", pr.number)
    for prefix, unit in _prefixed_units(snap):
        hold = _gate_reason(unit, defer_heavy)
        if hold:
            return Action("hold", prefix + hold, pr.number)
    if not can_merge_head(
        verified_head=pr.head_sha,
        live_head=pr.head_sha,
        heavy_released=defer_heavy or pr.heavy_state == "success" or APPROVED_HEAVY_LABEL in pr.labels,
        checks_green=True,
    ):
        return Action("hold", "head or gate not verified", pr.number)
    note = _heavy_approval_note(snap) + _ocr_waiver_note(snap)
    if stacked:
        return Action("merge-stack", "all layers green" + note, pr.number, pr.head_sha)
    return Action("merge", "all gates green" + note, pr.number, pr.head_sha)
def _approval_note(snap: Snapshot, blocked: Callable[[PrState], bool], label: str, outcome: str) -> str:
    return f"; {outcome} under the {label} standing approval" if any(blocked(u) and label in u.labels for u in (*snap.layers, snap.pr)) else ""
def _heavy_approval_note(snap: Snapshot) -> str:
    return _approval_note(snap, lambda u: u.heavy_state != "success", APPROVED_HEAVY_LABEL, "heavy-validation held")
def _ocr_waiver_note(snap: Snapshot) -> str:
    return _approval_note(snap, lambda u: not u.ocr_reviewed_head or bool(u.unconsumed_ocr_ids) or u.repair_report_hold, APPROVED_OCR_WAIVER_LABEL, "ocr-review uncovered")
def run_gh(args: Sequence[str]) -> str:
    try:
        if (cached := gh_conditional.read(args)) is not None:
            return cached
    except gh_conditional.ReadError as error:
        raise GhError(str(error)) from error
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False, timeout=180)
    if proc.returncode != 0: raise GhError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip()}")
    return proc.stdout
def run_git(args: Sequence[str], cwd: str | None) -> tuple[int, str]:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, timeout=300)
    return proc.returncode, proc.stdout + proc.stderr
def _flatten(text: str) -> list[Any]:
    return paged_items(text, None)
def _filenames(gh: GhRunner, path: str) -> list[str]:
    return [str(f["filename"]) for f in _flatten(gh(["api", "--paginate", f"{path}?per_page=100"]))]
def _deferred_for(comments: Sequence[str], head: str) -> bool:
    return any(_sha_matches(m.group(1), head) for body in comments for m in re.finditer(rf"{DEFERRAL_MARKER}\s+head=([0-9a-f]{{7,40}})", body))
def _report_head(comments: Sequence[dict[str, Any]]) -> str:
    for comment in reversed(comments):
        if str((comment.get("user") or {}).get("login") or "") in BOT_LOGINS and (match := MARKER_RE.match(str(comment.get("body") or "").split("\n", 1)[0].rstrip("\r"))): return match["head"] if match["status"] == "complete" else ""
    return ""
def _run_name(run: dict[str, Any]) -> str:
    return str(run.get("path") or "").split("@", 1)[0].rsplit("/", 1)[-1]
def _check_run(c: dict[str, Any], run_by_suite: dict[int, dict[str, Any] | None]) -> CheckRun:
    run = run_by_suite.get(int((c.get("check_suite") or {}).get("id") or 0))
    if run and c.get("head_sha") != run.get("head_sha"):
        run = None
    return CheckRun(
        str(c["name"]), str(c.get("status") or ""), c.get("conclusion"), str(c.get("started_at") or ""),
        event=str(run.get("event") or "") if run else "", run_id=int(run["id"]) if run else 0,
        workflow=_run_name(run) if run else "", run_attempt=int(run.get("run_attempt") or 0) if run else 0,
        check_id=int(c.get("id") or 0), completed_at=str(c.get("completed_at") or ""), html_url=str(c.get("html_url") or ""),
        run_started_at=str((run.get("run_started_at") or run.get("created_at") or "") if run else ""),
        pull_requests=tuple(int(pr["number"]) for pr in (run.get("pull_requests") or []) if pr.get("number") is not None) if run else (),
    )
def _listed_state(repo: str, item: dict[str, Any]) -> PrState:
    head_repo = (item.get("head") or {}).get("repo") or {}
    labels = tuple(str(l.get("name")) for l in item.get("labels", []))
    login = str((item.get("user") or {}).get("login") or "")
    is_bot = login.endswith("[bot]") or bool(BOT_PR_LABELS.intersection(labels))
    return PrState(number=int(item["number"]), head_sha=str(item["head"]["sha"]), base_ref=str(item["base"]["ref"]), branch=str(item["head"]["ref"]), cross_repo=str(head_repo.get("full_name") or "") != repo, draft=bool(item.get("draft")), labels=labels, body=str(item.get("body") or ""), is_bot_pr=is_bot)
def _run_by_suite(runs: Sequence[dict[str, Any]]) -> dict[int, dict[str, Any] | None]:
    by_suite: dict[int, dict[str, Any] | None] = {}
    for run in runs:
        if run.get("check_suite_id"):
            suite = int(run["check_suite_id"])
            by_suite[suite] = None if suite in by_suite else run
    return by_suite
def build_pr(gh: GhRunner, repo: str, item: dict[str, Any]) -> PrState:
    listed = _listed_state(repo, item)
    number, head, branch = listed.number, listed.head_sha, listed.branch
    runs = [r for doc in _json_docs(gh(["api", "--paginate", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"])) for r in (doc.get("workflow_runs", []) if isinstance(doc, dict) else [])]
    run_by_suite = _run_by_suite(runs)
    check_runs = tuple(_check_run(c, run_by_suite) for doc in _json_docs(gh(["api", "--paginate", f"repos/{repo}/commits/{head}/check-runs?per_page=100"])) for c in doc.get("check_runs", []))
    heavy = next((s.get("state") for s in json.loads(gh(["api", f"repos/{repo}/commits/{head}/statuses?per_page=100"])) if s.get("context") == HEAVY_CONTEXT), None)
    comment_docs = _flatten(gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100"]))
    comments = [str(c.get("body") or "") for c in comment_docs]
    ocr_match = OCR_STATE_RE.search(next((b for b in reversed(comments) if "ocr-review-state" in b), ""))
    ocr_reviewed_head = ocr_match.group(1) if ocr_match else ""
    unconsumed_ocr_ids, repair_report_hold = (), False
    if BATCH_LABEL not in listed.labels and ocr_reviewed_head:
        reviews = _flatten(gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews?per_page=100"]))
        review_comments = _flatten(gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/comments?per_page=100"]))
        unconsumed_ocr_ids = tuple(unconsumed_post_repair_findings(reviews, review_comments, comment_docs, head_sha=head))
        repair_report_hold = has_repair_report_hold(comment_docs, head_sha=head)
    active = any(_run_name(r) in (OCR_WORKFLOW, LOOP_WORKFLOW) and r.get("status") in ACTIVE_RUN_STATUSES for r in runs)
    loop_runs = [r for doc in _json_docs(gh(["api", f"repos/{repo}/actions/workflows/{LOOP_WORKFLOW}/runs?branch={branch}&per_page=10"])) for r in (doc.get("workflow_runs", []) if isinstance(doc, dict) else [])]
    loop_ok = any(r.get("conclusion") == "success" for r in loop_runs) or latest_repair_state(comment_docs, head) == "success"
    required, required_error, scope_jobs, files = _required_checks(gh, repo, number)
    state = replace(listed, check_runs=check_runs, heavy_state=heavy, active_review=active, ocr_reviewed_head=ocr_reviewed_head, ocr_deferred=_deferred_for(comments, head), loop_success=loop_ok, required_checks=required, required_error=required_error, report_head=_report_head(comment_docs), scope_jobs=scope_jobs, unconsumed_ocr_ids=unconsumed_ocr_ids, repair_report_hold=repair_report_hold, protected_paths=classify_protected_paths(files))
    if state.draft or state.cross_repo or _hold_marker(state): return state
    return replace(state, mergeable={True: "MERGEABLE", False: "CONFLICTING"}.get(json.loads(gh(["api", f"repos/{repo}/pulls/{number}"])).get("mergeable"), "UNKNOWN"))
def _required_checks(gh: GhRunner, repo: str, number: int) -> tuple[tuple[tuple[str, str], ...], str, tuple[tuple[str, bool, str], ...], tuple[str, ...]]:
    try:
        files = tuple(str(f["filename"]) for f in _flatten(gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/files?per_page=100"])))
        required, required_error, scope_jobs = _requirements(files)
        return required, required_error, scope_jobs, files
    except (GhError, OSError) as exc: return (), f"{type(exc).__name__}: {exc}", (), ()
def _requirements(files: Sequence[str]) -> tuple[tuple[tuple[str, str], ...], str, tuple[tuple[str, bool, str], ...]]:
    try:
        plan = select_scope(list(files), pull_request=True)
        return tuple((i["workflow"], i["name"]) for i in expected_identities(plan)), "", tuple((g, bool(j.get("selected")), str(j.get("reason") or "")) for g, j in sorted(plan["jobs"].items()))
    except (GhError, ScopeError, ValueError, KeyError, TypeError, OSError) as exc: return (), f"{type(exc).__name__}: {exc}", ()
def _restack_needed(gh: GhRunner, repo: str, lower: PrState, upper: PrState) -> bool:
    if (json.loads(gh(["api", f"repos/{repo}/commits/{lower.head_sha}"])).get("author") or {}).get("login") != BOT_LOGIN: return False
    return int(json.loads(gh(["api", f"repos/{repo}/compare/{upper.head_sha}...{lower.head_sha}"])).get("ahead_by", 0)) > 0
def build_snapshot(gh: GhRunner, repo: str, top_item: dict[str, Any], layer_items: Sequence[dict[str, Any]]) -> Snapshot:
    top, layers = build_pr(gh, repo, top_item), tuple(build_pr(gh, repo, i) for i in layer_items)
    order = (*layers, top)
    pair = next(((lo, up) for lo, up in zip(order, order[1:]) if _restack_needed(gh, repo, lo, up)), None)
    return Snapshot(pr=top, layers=layers, restack_needed=pair is not None, restack_pair=pair)
def restack(gh: GhRunner, git: GitRunner, repo: str, repo_dir: str, lower: PrState, upper: PrState) -> str:
    if git(["fetch", "--quiet", "origin", upper.branch, lower.branch], repo_dir)[0] != 0: return "error: fetch failed"
    old_lower = git(["merge-base", upper.head_sha, lower.head_sha], repo_dir)[1].strip()
    tmp = tempfile.mkdtemp(prefix="auto-merge-restack-")
    path = str(Path(tmp) / "tree")
    try:
        code, out = git(["worktree", "add", "--detach", path, upper.head_sha], repo_dir)
        if code != 0: return f"error: worktree add failed: {out.strip()[:200]}"
        if git(["rebase", "--onto", lower.head_sha, old_lower], path)[0] != 0:
            git(["rebase", "--abort"], path)
            marker = f"{RESTACK_MARKER} head={upper.head_sha}"
            if not any(marker in str(c.get("body") or "") for c in _flatten(gh(["api", "--paginate", f"repos/{repo}/issues/{upper.number}/comments?per_page=100"]))):
                gh(["api", "-X", "POST", f"repos/{repo}/issues/{upper.number}/comments", "-f", f"body={marker}\nauto-merge could not restack this PR onto the updated layer below it (rebase conflict). Rebase it manually; the stack stays held until then."])
            return "conflict"
        code, out = git(["push", f"--force-with-lease={upper.branch}:{upper.head_sha}", "origin", f"HEAD:refs/heads/{upper.branch}"], path)
        return "restacked" if code == 0 else f"error: push rejected: {out.strip()[:200]}"
    finally:
        git(["worktree", "remove", "--force", path], repo_dir)
        shutil.rmtree(tmp, ignore_errors=True)
def _solo_merge_integrity_ok(git: GitRunner, repo_dir: str, base_ref: str, head_sha: str) -> bool:
    if git(["fetch", "--quiet", "origin", base_ref, head_sha], repo_dir)[0] != 0:
        return False
    tmp = tempfile.mkdtemp(prefix="auto-merge-integrity-")
    path = str(Path(tmp) / "tree")
    try:
        if git(["worktree", "add", "--detach", path, head_sha], repo_dir)[0] != 0:
            return False
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().with_name("merge_integrity.py")),
                "--repo",
                path,
                "--pr-preview-base",
                f"origin/{base_ref}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
        return proc.returncode == 0
    finally:
        git(["worktree", "remove", "--force", path], repo_dir)
        shutil.rmtree(tmp, ignore_errors=True)
def execute(action: Action, snap: Snapshot, gh: GhRunner, git: GitRunner, repo: str, repo_dir: str) -> str:
    n, head = action.pr, action.head_sha
    if action.kind == "merge":
        if git is not None and BATCH_LABEL not in snap.pr.labels and (Path(repo_dir) / ".git").exists():
            if not _solo_merge_integrity_ok(git, repo_dir, snap.pr.base_ref, head):
                return "error: merge integrity failed"
        gh(["api", "-X", "PUT", f"repos/{repo}/pulls/{n}/merge", "-f", "merge_method=squash", "-f", f"sha={head}"])
        if snap.pr.branch and not _flatten(gh(["api", f"repos/{repo}/pulls?state=open&base={snap.pr.branch}&per_page=1"])):
            gh(["api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{snap.pr.branch}"])
            return "merged; branch deleted"
        return "merged"
    if action.kind == "merge-stack":
        gh(["api", "-X", "PUT", f"repos/{repo}/pulls/{n}/merge-async", "-f", "merge_method=squash", "-f", f"sha={head}"])
        return "merge-async requested"
    if action.kind == "update-branch":
        gh(["api", "-X", "PUT", f"repos/{repo}/pulls/{n}/update-branch", "-f", f"expected_head_sha={head}"])
        return "update-branch requested"
    return restack(gh, git, repo, repo_dir, *snap.restack_pair) if action.kind == "restack" and snap.restack_pair is not None else ""
def act(action: Action, snap: Snapshot, gh: GhRunner, git: GitRunner, repo: str, repo_dir: str, *, read_at: float) -> str:
    lock, landing = merge_lock.from_env(), action.kind in LANDING_KINDS
    with lock.acting(landing=landing, read_at=read_at) as refused:
        if refused: return f"deferred: {refused}"
        try: return execute(action, snap, gh, git, repo, repo_dir)
        finally:
            if landing:
                lock.landed()
def load_units(gh: GhRunner, repo: str) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    items, units, claimed = _flatten(gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100"])), [], set()
    for item in items:
        stack = item.get("stack")
        if not stack or int(stack["position"]) != int(stack["size"]): continue
        layers = sorted((i for i in items if (i.get("stack") or {}).get("number") == stack["number"] and int(i["stack"]["position"]) < int(stack["size"])), key=lambda i: int(i["stack"]["position"]))
        claimed.update(int(i["number"]) for i in layers)
        claimed.add(int(item["number"]))
        units.append((item, layers))
    return [*units, *((i, []) for i in items if int(i["number"]) not in claimed)]
def _summary_enabled() -> bool:
    return os.environ.get("AUTOMERGE_CI_SUMMARY", "on").strip().casefold() != SUMMARY_OFF
def _owner_login(gh: GhRunner) -> str:
    if configured := os.environ.get("AUTO_MERGE_ACTOR", "").strip(): return configured
    try:
        login = gh(["api", "user", "--jq", ".login"]).strip()
    except GhError as exc:
        if "Resource not accessible by integration" in str(exc): return BOT_LOGIN
        raise
    if not login: raise GhError("token owner login is empty")
    return login
def _sticky_summary(comments: Sequence[dict[str, Any]], login: str) -> dict[str, Any] | None:
    return next((c for c in reversed(comments) if str((c.get("user") or {}).get("login") or "") == login and str(c.get("body") or "").startswith(SUMMARY_MARKER)), None)
def _upsert_summary(gh: GhRunner, repo: str, state: PrState, action: Action, login: str, comments: Sequence[dict[str, Any]] | None = None) -> str:
    from gh_batch_merge._ci_summary import render as render_summary
    body, number = render_summary(state, action).strip(), state.number
    if comments is None:
        comments = _flatten(gh(["api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100"]))
    existing = _sticky_summary(comments, login)
    if existing is None:
        gh(["api", "-X", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={body}"])
        return "created"
    if str(existing.get("body") or "").strip() == body: return "unchanged"
    gh(["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{int(existing['id'])}", "-f", f"body={body}"])
    return "updated"
def _summaries(gh: GhRunner, repo: str, snap: Snapshot, action: Action, dry_run: bool, owner: Callable[[], str] | None = None, comments: Mapping[int, Sequence[dict[str, Any]]] | None = None) -> dict[int, tuple[str, str]]:
    if dry_run: return {}
    states = (*snap.layers, snap.pr)
    if not _summary_enabled(): return {s.number: (SUMMARY_OFF, "") for s in states}
    try:
        login = owner() if owner else _owner_login(gh)
    except (GhError, ValueError) as exc: return {s.number: ("", f"owner lookup failed: {exc}") for s in states}
    results = {}
    for s in states:
        try:
            results[s.number] = (_upsert_summary(gh, repo, s, action, login, None if comments is None else comments[s.number]), "")
        except (GhError, KeyError, ValueError, TypeError, AttributeError) as exc:
            results[s.number] = ("", f"{type(exc).__name__}: {exc}")
    return results
def _listed_snapshot(repo: str, top_item: dict[str, Any], layer_items: Sequence[dict[str, Any]]) -> Snapshot:
    return Snapshot(pr=_listed_state(repo, top_item), layers=tuple(_listed_state(repo, i) for i in layer_items))
def _fact_state(listed: PrState, facts: pr_graphql.PullFacts) -> PrState:
    required, required_error, scope_jobs = _requirements(facts.files)
    return replace(listed, check_runs=tuple(_check_run(c, _run_by_suite(facts.runs)) for c in facts.check_runs), required_checks=required, required_error=required_error, scope_jobs=scope_jobs, protected_paths=classify_protected_paths(facts.files))
def _settled_facts(gh: GhRunner, repo: str, units: Sequence[tuple[dict[str, Any], list[dict[str, Any]]]]) -> tuple[dict[int, pr_graphql.PullFacts], str]:
    numbers: set[int] = set()
    for top_item, layer_items in units:
        try:
            if _listed_action(_listed_snapshot(repo, top_item, layer_items)) is not None:
                numbers.update(int(i["number"]) for i in (top_item, *layer_items))
        except (KeyError, ValueError, TypeError): continue
    if not numbers: return {}, ""
    try: return pr_graphql.fetch(gh, repo, numbers), ""
    except (GhError, pr_graphql.SnapshotError, ValueError, KeyError, TypeError, IndexError) as exc: return {}, f"{type(exc).__name__}: {exc}"
def _settled_summaries(gh: GhRunner, repo: str, unit: tuple[dict[str, Any], list[dict[str, Any]]], action: Action, snapshot: tuple[dict[int, pr_graphql.PullFacts], str], owner: Callable[[], str]) -> dict[int, tuple[str, str]]:
    top_item, layer_items = unit
    states = (*_listed_snapshot(repo, top_item, layer_items).layers, _listed_snapshot(repo, top_item, layer_items).pr)
    facts, error = snapshot
    if not _summary_enabled(): return {s.number: (SUMMARY_OFF, "") for s in states}
    if error: return {s.number: ("", f"snapshot unavailable: {error}") for s in states}
    try:
        if all(s.number in facts and facts[s.number].head_sha == s.head_sha for s in states):
            full = tuple(_fact_state(s, facts[s.number]) for s in states)
            return _summaries(gh, repo, Snapshot(pr=full[-1], layers=full[:-1]), action, False, owner, {s.number: facts[s.number].comments for s in states})
        return _summaries(gh, repo, build_snapshot(gh, repo, top_item, layer_items), action, False, owner)
    except (GhError, KeyError, ValueError, TypeError) as exc: return {s.number: ("", f"{type(exc).__name__}: {exc}") for s in states}
def _apply_config(cfg: Config) -> None:
    global _CFG, ADVISORY_CHECKS, FOCUSED_CHECK, FOCUSED_WORKFLOW, HEAVY_CONTEXT
    global OCR_WORKFLOW, LOOP_WORKFLOW, BOT_LOGIN, CORE_MAIN_WORKFLOWS
    global LANE_C_PROTECTED_PREFIXES, LANE_C_AUTH_MIGRATION_RE
    _CFG = cfg
    ADVISORY_CHECKS = frozenset(cfg.advisory_checks)
    FOCUSED_CHECK, FOCUSED_WORKFLOW, HEAVY_CONTEXT = cfg.focused_check, cfg.focused_workflow, cfg.heavy_context
    OCR_WORKFLOW, LOOP_WORKFLOW, BOT_LOGIN = cfg.ocr_workflow, cfg.repair_workflow, cfg.default_bot_login
    CORE_MAIN_WORKFLOWS = frozenset(cfg.core_main_workflows)
    LANE_C_PROTECTED_PREFIXES = cfg.sensitive_exact_paths
    LANE_C_AUTH_MIGRATION_RE = re.compile("|".join(f"(?:{p})" for p in cfg.sensitive_path_patterns)) if cfg.sensitive_path_patterns else re.compile(r"(?!x)x")
def main(argv: Sequence[str] | None = None, gh: GhRunner = run_gh, git: GitRunner = run_git) -> int:
    parser = argparse.ArgumentParser(description="Merge green PRs under the auto-merge gate (one landing per run).")
    for f, kw in (("--repo", {"default": None}), ("--state-file", {"default": "auto-merge-state.json"}), ("--repo-dir", {"default": "."}), ("--pr", {"type": int, "default": None}), ("--dry-run", {"action": "store_true"}), ("--no-summary", {"action": "store_true"})):
        parser.add_argument(f, **kw)
    args = parser.parse_args(argv)
    _apply_config(load_config(Path(args.repo_dir)))
    try:
        budget = json.loads(gh(["api", "rate_limit"])).get("resources", {}).get("core", {})
        if int(budget.get("remaining", -1)) < int(os.environ.get("AUTOMERGE_MIN_CORE_REMAINING", "200")):
            print(f"auto-merge: deferring sweep; core budget {budget.get('remaining')}/{budget.get('limit')} (resets {budget.get('reset')})")
            return 0
    except (ValueError, KeyError, TypeError, AttributeError): pass
    repo = args.repo or gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()
    now, records, landed, owner = datetime.now(timezone.utc).isoformat(timespec="seconds"), [], False, functools.cache(lambda: _owner_login(gh))
    units = [(t, ls) for t, ls in load_units(gh, repo) if args.pr is None or args.pr in [int(i["number"]) for i in (t, *ls)]]
    check_main_red = functools.cache(lambda: is_main_red(gh, repo) if os.environ.get("AUTOMERGE_REQUIRE_MAIN_GREEN", "on").strip().casefold() != "off" else False)
    quiet = args.dry_run or args.no_summary
    snapshot = _settled_facts(gh, repo, units) if not quiet and _summary_enabled() else ({}, "")
    for top_item, layer_items in units:
        numbers, snap, settled, read_at = [int(i["number"]) for i in (top_item, *layer_items)], None, None, time.time()
        try:
            settled = _listed_action(_listed_snapshot(repo, top_item, layer_items))
            if settled is None:
                snap = build_snapshot(gh, repo, top_item, layer_items)
                action = decide(snap)
                if action.kind in LANDING_KINDS and check_main_red():
                    snap = replace(snap, pr=replace(snap.pr, main_red=True), layers=tuple(replace(layer, main_red=True) for layer in snap.layers))
                    action = decide(snap)
            else:
                action = settled
        except (GhError, KeyError, ValueError, TypeError) as exc:
            action = Action("hold", f"error: {exc}", numbers[0])
        outcome = ""
        if action.kind in LANDING_KINDS and landed:
            outcome = "deferred: one landing per invocation"
        elif snap is not None and not args.dry_run and action.kind not in ("hold", "skip"):
            try:
                outcome = act(action, snap, gh, git, repo, args.repo_dir, read_at=read_at)
            except GhError as exc:
                outcome = f"error: {exc}"
            if outcome.startswith("conflict"):
                action = Action("hold", "restack conflict; manual rebase needed", action.pr)
            elif action.kind in LANDING_KINDS and not outcome.startswith(("error", "deferred")):
                landed = True
        summaries = {} if quiet else (_settled_summaries(gh, repo, (top_item, layer_items), action, snapshot, owner) if settled is not None else (_summaries(gh, repo, snap, action, False, owner) if snap is not None else {}))
        units_heads = {int(i["number"]): str(i["head"]["sha"]) for i in (top_item, *layer_items)}
        for number in numbers:
            rec = {"number": number, "head": units_heads[number], "action": action.kind, "reason": action.reason, "outcome": outcome, "evaluated_at": now, "summary": summaries.get(number, ("", ""))[0], "summary_error": summaries.get(number, ("", ""))[1]}
            records.append(rec)
            print(json.dumps(rec))
    Path(args.state_file).write_text(json.dumps({"evaluated_at": now, "dry_run": args.dry_run, "prs": records}, indent=2) + "\n", encoding="utf-8")
    return 0
if __name__ == "__main__": raise SystemExit(main())
