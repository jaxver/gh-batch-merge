"""Heavy validation admission for PR heads."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from gh_batch_merge import _gh_conditional as gh_conditional
from gh_batch_merge._gh_json import paged_items
from gh_batch_merge._gh_json import same_sha as _same_sha
from gh_batch_merge._scope import select_scope
from gh_batch_merge._tier0 import TIER1_JOB_NAMES, expected_identities, resolve_verdict
from gh_batch_merge._tier0 import is_tier0 as is_tier0_name
from gh_batch_merge.config import Config, load_config
from gh_batch_merge.review_admission_controller import can_dispatch_review_lap, can_release_heavy

_CFG = load_config()
STATUS_CONTEXT, STATUS_DESCRIPTION_LIMIT = _CFG.heavy_context, 140
FOCUSED_WORKFLOW = _CFG.focused_workflow
HEAVY_WORKFLOWS = dict(_CFG.heavy_workflows)
AGGREGATE_JOB_NAMES = dict(_CFG.aggregate_job_names)
LOOP_WORKFLOW_NAME, LOOP_WORKFLOW_FILE, LOOP_DISPATCH_REF, HEAVY_DISPATCH_REF = _CFG.repair_workflow_name, _CFG.repair_workflow, "main", "main"
OCR_WORKFLOW_NAME, REVIEW_WORKFLOW_NAMES = _CFG.ocr_workflow_name, frozenset({_CFG.repair_workflow_name, _CFG.ocr_workflow_name})
ACTIVE_RUN_STATUSES, OK_CONCLUSIONS, PR_GATE_EVENTS = frozenset({"queued", "in_progress"}), frozenset({"success", "skipped", "neutral"}), frozenset({"", "pull_request"})
RUN_TITLE_RE, HEAVY_TITLE_RE, RUN_URL_RE = re.compile(r"PR#(\d+)(?:\s+([0-9a-f]{7,40}))?"), re.compile(r"heavy PR#(\d+)(?:\s+([0-9a-f]{7,40}))?"), re.compile(r"/actions/runs/(\d+)")
DEFERRAL_MARKER, BATCHED_LABEL, REPAIR_META_MARKER, REGRESSION_MARKER = "agent-pr-review-loop-deferral", "queue-batched", "agent-pr-repair-meta", "repair-regression head={head}"
BATCHED_LABELS, HEAVY_ELIGIBLE_LABELS = frozenset({BATCHED_LABEL, "batch-queued", "batch-sailed"}), frozenset({"batch", "batch-solo"})
PRE_EXISTING, REGRESSION, UNATTRIBUTED, RERUN, NO_RERUN = "pre-existing", "regression", "unattributed", "rerun", "none"
LAP_LIVE, LAP_PASSED, LAP_NO_EVIDENCE = "live", "passed", "none"
RUN_FIELDS = "databaseId,displayTitle,status,conclusion,headSha,event,workflowName,url,createdAt"
class GhError(RuntimeError):
    """A gh invocation failed."""
GhRunner = Callable[[Sequence[str]], str]
def _text(value: str) -> str:
    return value if len(value) <= STATUS_DESCRIPTION_LIMIT else value[: STATUS_DESCRIPTION_LIMIT - 3] + "..."
def _is_running(check: dict[str, Any]) -> bool:
    return check.get("status") != "completed" or check.get("conclusion") is None
def is_tier0(check_run: dict[str, Any]) -> bool:
    return is_tier0_name(str(check_run.get("name") or ""))
def _event_by_run(runs: Sequence[dict[str, Any]]) -> dict[int, str]:
    return {int(r["databaseId"]): str(r.get("event") or "") for r in runs if r.get("databaseId") is not None}
def _selected_tier0(check_runs: Sequence[dict[str, Any]], event_by_run: dict[int, str] | None = None) -> list[dict[str, Any]]:
    kept = [c for c in check_runs if is_tier0(c)]
    if event_by_run is not None:
        kept = [c for c in kept if event_by_run.get(_run_id(c), "pull_request") in PR_GATE_EVENTS]
    newest: dict[str, dict[str, Any]] = {}
    for c in kept:
        name = str(c.get("name") or "")
        if (cur := newest.get(name)) is None or (_run_id(c) or 0) >= (_run_id(cur) or 0):
            newest[name] = c
    return list(newest.values())
def _selected_red(check_runs: Sequence[dict[str, Any]], event_by_run: dict[int, str] | None = None) -> list[dict[str, Any]]:
    return [c for c in _selected_tier0(check_runs, event_by_run) if not _is_running(c) and c.get("conclusion") not in OK_CONCLUSIONS]
def classify_tier0(check_runs: Sequence[dict[str, Any]], event_by_run: dict[int, str] | None = None) -> dict[str, Any]:
    tier0, red = _selected_tier0(check_runs, event_by_run), _selected_red(check_runs, event_by_run)
    state = "running" if any(_is_running(c) for c in tier0) else ("red" if red else "green")
    return {"state": state, "red_checks": [str(c["name"]) for c in red]}
def classify_red_check(parent_result: str | None, run_attempt: int | None) -> tuple[str, str]:
    if parent_result == "failure": return PRE_EXISTING, NO_RERUN
    return (REGRESSION if parent_result == "success" else UNATTRIBUTED), (RERUN if run_attempt == 1 else NO_RERUN)
def _run_id(check: dict[str, Any]) -> int | None:
    return next((int(m.group(1)) for k in ("details_url", "html_url") if (m := RUN_URL_RE.search(str(check.get(k) or "")))), None)
def _title_ref(run: dict[str, Any]) -> tuple[str, str | None] | None:
    return (m.group(1), m.group(2)) if (m := RUN_TITLE_RE.search(str(run.get("displayTitle") or ""))) else None
def _is_active_review(run: dict[str, Any], pr_number: int) -> bool:
    ref = _title_ref(run)
    return run.get("workflowName") in REVIEW_WORKFLOW_NAMES and run.get("status") in ACTIVE_RUN_STATUSES and ref is not None and ref[0] == str(pr_number)
def _blocks_head(run: dict[str, Any], head: str) -> bool:
    ref = _title_ref(run)
    return ref is None or ref[1] is None or _same_sha(ref[1], head)
def _names_deferral(body: str, head: str) -> bool:
    return bool(m := re.search(rf"{DEFERRAL_MARKER}\s+head=([0-9a-f]{{7,40}})", body)) and _same_sha(m.group(1), head)
def _deferral_names(comments: Sequence[str], head: str) -> bool:
    return any(_names_deferral(body, head) for body in comments)
def _deferral_created_at(records: Sequence[dict[str, Any]], head: str) -> str | None:
    return max((t for r in records if _names_deferral(str(r.get("body") or ""), head) and (t := str(r.get("created_at") or ""))), default=None)
def _repair_base_head(comments: Sequence[str], head: str) -> str | None:
    base = None
    for body in comments:
        if REPAIR_META_MARKER in body:
            vals = dict(re.findall(r"^(\w+)=(\S+)\s*$", body, flags=re.MULTILINE))
            if vals.get("repair_head") == head and vals.get("base_head"):
                base = vals["base_head"]
    return base
def _title_names_pr_head(run: dict[str, Any], pr_number: int, head: str, *, dispatch: bool) -> bool:
    text = str(run.get("displayTitle") or "")
    if dispatch:
        m = HEAVY_TITLE_RE.search(text)
        if m is None or m.group(2) is None: return False
        number, sha = m.group(1), m.group(2)
    else:
        ref = RUN_TITLE_RE.search(text)
        if ref is None: return True
        number, sha = ref.group(1), ref.group(2)
    return number == str(pr_number) and (sha is None or _same_sha(sha, head))
def _run_is(run: dict[str, Any], event: str, workflow_name: str, pr_number: int, head: str) -> bool:
    if run.get("event") != event or run.get("workflowName") != workflow_name: return False
    return _title_names_pr_head(run, pr_number, head, dispatch=True) if event == "workflow_dispatch" else (run.get("headSha") == head and _title_names_pr_head(run, pr_number, head, dispatch=False))
@dataclass(frozen=True)
class Snapshot:
    pr_number: int
    branch: str
    head_sha: str
    current_head_sha: str
    check_runs: list[dict[str, Any]]
    runs: list[dict[str, Any]]
    comments: list[str]
    parent_check_runs: list[dict[str, Any]] = field(default_factory=list)
    last_status: tuple[str, str] | None = None
    deferral_created_at: str | None = None
    tier0: Any = None
    inherit_heavy_evidence: bool = False
@dataclass(frozen=True)
class RegressionReport:
    head: str
    base_head: str
    repair_head: str
    checks: tuple[str, ...]
    attribution: str
    run_urls: tuple[str, ...]
    def comment_body(self) -> str:
        return "\n".join([REGRESSION_MARKER.format(head=self.repair_head), f"head={self.head}", f"base_head={self.base_head}", f"repair_head={self.repair_head}", f"checks={','.join(self.checks)}", f"attribution={self.attribution}", f"runs={' '.join(self.run_urls)}", f"revert: git revert --no-commit {self.base_head}..{self.repair_head}"])
@dataclass(frozen=True)
class Decision:
    state: str | None
    description: str = ""
    release: bool = False
    dispatch: tuple[str, ...] = ()
    rerun_run_ids: tuple[int, ...] = ()
    regression: RegressionReport | None = None
    self_heal_loop: bool = False
def _pr_commit_shas(runner: GhRunner, repo: str, pr_number: int) -> list[str]:
    return [str(i.get("sha") or "") for i in paged_items(runner(["api", "--paginate", f"repos/{repo}/pulls/{pr_number}/commits?per_page=100"]), None) if isinstance(i, dict) and i.get("sha")]
def _heavy_status_state(runner: GhRunner, repo: str, sha: str) -> str | None:
    status = json.loads(runner(["api", f"repos/{repo}/commits/{sha}/status?per_page=100"]))
    return next((str(e.get("state") or "") or None for e in status.get("statuses", []) if e.get("context") == STATUS_CONTEXT), None)
def _tree_blobs(runner: GhRunner, repo: str, ref: str) -> dict[str, str]:
    commit = json.loads(runner(["api", f"repos/{repo}/commits/{ref}"]))
    if not (tree_sha := str(((commit.get("commit") or {}).get("tree") or {}).get("sha") or "")): raise GhError(f"commit {ref[:7]} carries no tree sha")
    tree = json.loads(runner(["api", f"repos/{repo}/git/trees/{tree_sha}?recursive=1"]))
    if tree.get("truncated"):
        raise GhError(f"tree for {ref[:7]} is truncated; cannot verify inherited heavy evidence")
    return {str(e.get("path")): str(e.get("sha")) for e in tree.get("tree", []) if e.get("type") == "blob" and e.get("path")}
def main_absorb_base(runner: GhRunner, repo: str, pr_number: int, head_sha: str) -> str | None:
    try:
        shas = [s for s in _pr_commit_shas(runner, repo, pr_number) if s]
        if len(shas) < 2 or shas[-1] != head_sha: return None
        parents = [str(p.get("sha") or "") for p in json.loads(runner(["api", f"repos/{repo}/commits/{head_sha}"])).get("parents", [])]
        if len(parents) != 2 or parents[0] != shas[-2] or not parents[1]: return None
        main_tip = str(((json.loads(runner(["api", f"repos/{repo}/git/ref/heads/{HEAVY_DISPATCH_REF}"])).get("object") or {}).get("sha")) or "")
        if not main_tip or (parents[1] != main_tip and str(json.loads(runner(["api", f"repos/{repo}/compare/{parents[1]}...{main_tip}"])).get("status") or "") != "ahead"): return None
        candidate = shas[-2]
        cand_b, head_b, main_b = _tree_blobs(runner, repo, candidate), _tree_blobs(runner, repo, head_sha), _tree_blobs(runner, repo, main_tip)
        foreign = {p for p in set(cand_b) | set(head_b) if cand_b.get(p) != head_b.get(p) and head_b.get(p) != main_b.get(p)}
        if foreign:
            base = str(((json.loads(runner(["api", f"repos/{repo}/compare/{candidate}...{parents[1]}"])).get("merge_base_commit") or {}).get("sha")) or "")
            base_b = _tree_blobs(runner, repo, base) if base else None
            if base_b is None or any(cand_b.get(p) == base_b.get(p) or main_b.get(p) == base_b.get(p) for p in foreign): return None
    except (OSError, GhError, ValueError, TypeError, KeyError): return None
    return candidate
def _inherit_heavy_evidence(runner: GhRunner, repo: str, snap: Snapshot) -> Decision | None:
    try:
        candidate = main_absorb_base(runner, repo, snap.pr_number, snap.head_sha)
        if candidate is None or _heavy_status_state(runner, repo, candidate) != "success": return None
    except (OSError, GhError, ValueError, TypeError, KeyError): return None
    return Decision("success", _text(f"heavy evidence inherited from {candidate[:7]}: head only merges main onto it"), release=True)
def _release_decision(runner: GhRunner, repo: str, snap: Snapshot) -> Decision:
    head = snap.head_sha
    heavy = [w for w, name in HEAVY_WORKFLOWS.items() if any(_run_is(r, "pull_request", name, snap.pr_number, head) for r in snap.runs)]
    if not heavy: return Decision("success", "no heavy workflow for this head", release=True)
    dispatches = {w: _latest_dispatch(snap.runs, snap.pr_number, head, HEAVY_WORKFLOWS[w]) for w in heavy}
    missing = tuple(w for w in heavy if not dispatches[w])
    cancelled = {w: _cancelled_lap_resolution(runner, repo, snap, w) for w in missing}
    redispatch = tuple(w for w in missing if cancelled[w] == LAP_NO_EVIDENCE)
    if len(redispatch) == len(heavy) and snap.inherit_heavy_evidence and not any(_is_active_review(r, snap.pr_number) for r in snap.runs):
        if (inherited := _inherit_heavy_evidence(runner, repo, snap)) is not None: return inherited
    if redispatch: return Decision("pending", "running", release=True, dispatch=redispatch)
    if LAP_LIVE in cancelled.values(): return Decision("pending", "held: cancelled heavy lap still running", release=True)
    remaining = [w for w in heavy if w not in cancelled]
    if any(r.get("status") != "completed" for w in remaining for r in dispatches[w]): return Decision("pending", "running", release=True)
    failed = [w for w in remaining if any(r.get("conclusion") not in OK_CONCLUSIONS for r in dispatches[w])]
    if failed:
        failed, dispatches, stale = _resolve_stale_main_failures(runner, repo, snap, failed, dispatches)
        if stale: return Decision("pending", _text("running"), release=True, dispatch=tuple(stale))
    if failed: return Decision("failure", _text(f"heavy validation failed: {', '.join(failed)}"), release=True)
    if any(r.get("conclusion") != "success" for w in remaining for r in dispatches[w]): return Decision("pending", "held: heavy evidence not conclusive", release=True)
    conclusions = {w: _aggregate_conclusion(runner, repo, int(dispatches[w][0].get("databaseId") or 0), AGGREGATE_JOB_NAMES[w]) for w in remaining}
    if red := [w for w in remaining if conclusions[w] is not None and conclusions[w] not in OK_CONCLUSIONS]: return Decision("failure", _text(f"heavy validation failed: {', '.join(red)}"), release=True)
    if any(conclusions[w] != "success" for w in remaining): return Decision("pending", "held: heavy aggregate not conclusive", release=True)
    return Decision("success", "heavy validation passed", release=True)
def _current_run_attempt(runner: GhRunner, repo: str, run_id: int) -> int | None:
    try:
        value = json.loads(runner(["api", f"repos/{repo}/actions/runs/{run_id}", "--jq", ".run_attempt"]).strip())
        attempt = int(value.get("run_attempt") if isinstance(value, dict) else value)
    except (ValueError, TypeError): return None
    return attempt if attempt >= 1 else None
def _attempt_jobs(runner: GhRunner, repo: str, run_id: int) -> tuple[int, list[dict[str, Any]]] | None:
    if run_id <= 0 or (attempt := _current_run_attempt(runner, repo, run_id)) is None: return None
    text = runner(["api", "--paginate", f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"])
    return attempt, [j for j in paged_items(text, "jobs") if isinstance(j, dict)]
def _in_attempt(job: dict[str, Any], run_id: int, attempt: int) -> bool:
    return int(job.get("run_id") or 0) == run_id and int(job.get("run_attempt") or 0) == attempt
def _aggregate_conclusion(runner: GhRunner, repo: str, run_id: int, job_name: str) -> str | None:
    if (listed := _attempt_jobs(runner, repo, run_id)) is None: return None
    attempt, jobs = listed
    named = [j for j in jobs if j.get("name") == job_name]
    if len(named) != 1 or not _in_attempt(named[0], run_id, attempt) or named[0].get("status") != "completed" or not named[0].get("conclusion"): return None
    return str(named[0]["conclusion"])
def _main_tip(runner: GhRunner, repo: str) -> str | None:
    try: return str(((json.loads(runner(["api", f"repos/{repo}/git/ref/heads/{HEAVY_DISPATCH_REF}"])).get("object") or {}).get("sha")) or "") or None
    except (GhError, ValueError, TypeError, KeyError): return None
def _resolve_stale_main_failures(runner: GhRunner, repo: str, snap: Snapshot, failed: list[str], dispatches: dict[str, list[dict[str, Any]]]) -> tuple[list[str], dict[str, list[dict[str, Any]]], list[str]]:
    if (tip := _main_tip(runner, repo)) is None: return failed, dispatches, []
    stale, latched, replaced = [], [], {}
    for w in failed:
        on_tip = [r for r in snap.runs if _run_is(r, "workflow_dispatch", HEAVY_WORKFLOWS[w], snap.pr_number, snap.head_sha) and r.get("conclusion") != "cancelled" and _same_sha(str(r.get("headSha") or ""), tip)]
        if not on_tip:
            stale.append(w)
        else:
            best = min(on_tip, key=lambda r: int(r.get("databaseId") or 0))
            if best.get("conclusion") not in OK_CONCLUSIONS:
                latched.append(w)
            else:
                replaced[w] = [best]
    return latched, dispatches | replaced, stale if stale else []
def _cancelled_lap_state(runner: GhRunner, repo: str, run_id: int, aggregate_job: str) -> str:
    if (listed := _attempt_jobs(runner, repo, run_id)) is None: return LAP_NO_EVIDENCE
    attempt, all_jobs = listed
    jobs = [j for j in all_jobs if _in_attempt(j, run_id, attempt)]
    if any(j.get("status") != "completed" for j in jobs): return LAP_LIVE
    aggs = [j for j in jobs if j.get("name") == aggregate_job]
    heavy_not_green = [j for j in jobs if j.get("name") in TIER1_JOB_NAMES and j.get("conclusion") not in OK_CONCLUSIONS]
    return LAP_PASSED if len(aggs) == 1 and aggs[0].get("conclusion") == "success" and not heavy_not_green else LAP_NO_EVIDENCE
def _cancelled_lap_resolution(runner: GhRunner, repo: str, snap: Snapshot, workflow: str) -> str:
    laps = sorted((r for r in snap.runs if _run_is(r, "workflow_dispatch", HEAVY_WORKFLOWS[workflow], snap.pr_number, snap.head_sha) and r.get("conclusion") == "cancelled"), key=lambda r: int(r.get("databaseId") or 0), reverse=True)
    newest = LAP_NO_EVIDENCE
    for idx, lap in enumerate(laps):
        state = _cancelled_lap_state(runner, repo, int(lap.get("databaseId") or 0), AGGREGATE_JOB_NAMES[workflow])
        if state == LAP_LIVE: return LAP_LIVE
        if idx == 0:
            newest = state
    return newest
def _fetch_run_attempt(runner: GhRunner, repo: str, run_id: int) -> int | None:
    try: return _current_run_attempt(runner, repo, run_id)
    except GhError: return None
def _latest_dispatch(runs: Sequence[dict[str, Any]], pr_number: int, head: str, workflow_name: str) -> list[dict[str, Any]]:
    valid = [r for r in runs if _run_is(r, "workflow_dispatch", workflow_name, pr_number, head) and r.get("conclusion") != "cancelled"]
    return [min(valid, key=lambda r: int(r.get("databaseId") or 0))] if valid else []
def _red_decision(runner: GhRunner, repo: str, snap: Snapshot, reds: list[dict[str, Any]]) -> Decision:
    if (base := _repair_base_head(snap.comments, snap.head_sha)) is None: return Decision("pending", _text(f"held: tier 0 red ({', '.join(str(c['name']) for c in reds)})"))
    attempts = {rid: _fetch_run_attempt(runner, repo, rid) for rid in filter(None, (_run_id(c) for c in reds))}
    parent = {str(c["name"]): c.get("conclusion") for c in snap.parent_check_runs}
    rows = [(c, rid, *classify_red_check(parent.get(str(c["name"])), attempts.get(rid))) if (rid := _run_id(c)) is not None else (c, None, classify_red_check(parent.get(str(c["name"])), None)[0], NO_RERUN) for c in reds]
    if rerun := [r for r in rows if r[3] == RERUN]: return Decision("pending", _text(f"held: rerun of {', '.join(str(r[0]['name']) for r in rerun)} (attempt 2)"), rerun_run_ids=tuple(dict.fromkeys(r[1] for r in rerun)))
    if confirmed := [r for r in rows if r[2] in (REGRESSION, UNATTRIBUTED)]:
        report = RegressionReport(head=snap.head_sha, base_head=base, repair_head=snap.head_sha, checks=tuple(str(r[0]["name"]) for r in confirmed), attribution=",".join(f"{r[0]['name']}={r[2]}" for r in confirmed), run_urls=tuple(str(r[0].get("html_url") or r[0].get("details_url") or "") for r in confirmed))
        return Decision("failure", _text(f"repair regression: {', '.join(report.checks)}; see comment"), regression=report)
    return Decision("pending", "held: tier 0 red (pre-existing on parent)")
def _verdict_hold(runner: GhRunner, repo: str, snap: Snapshot) -> Decision | None:
    v = snap.tier0
    if v.state == "red": return _red_decision(runner, repo, snap, [{"name": ref["name"], "conclusion": ref["conclusion"], "html_url": ref["url"], "details_url": ref["url"]} for ref in v.red])
    if v.state == "blocked": return Decision("pending", _text(f"held: tier 0 blocked ({', '.join(ref['name'] for ref in v.blocked)})"))
    if v.state == "indeterminate": return Decision("pending", _text(f"held: tier 0 {f'missing {chr(44).join(v.missing)}' if v.missing else 'not conclusive'}"))
    return None
def _hold_or_release(runner: GhRunner, repo: str, snap: Snapshot, active: list[dict[str, Any]], deferred: bool) -> Decision:
    if snap.tier0 is None:
        return _legacy_hold(runner, repo, snap, active, deferred)
    held = _verdict_hold(runner, repo, snap)
    if held is not None:
        return held
    blocking = [r for r in active if _blocks_head(r, snap.head_sha)]
    if blocking:
        return Decision("pending", _text(f"held: waiting for {blocking[0].get('url')}"))
    if deferred:
        return Decision("pending", "held: waiting for loop (OCR deferral)")
    if not can_release_heavy(tier0_verdict="green", active_review_live=False, same_head=snap.head_sha == snap.current_head_sha):
        return Decision(state=None)
    return _release_decision(runner, repo, snap)
def _legacy_hold(runner: GhRunner, repo: str, snap: Snapshot, active: list[dict[str, Any]], deferred: bool) -> Decision:
    tier0 = classify_tier0(snap.check_runs, _event_by_run(snap.runs))
    if not _selected_tier0(snap.check_runs, _event_by_run(snap.runs)): return Decision("pending", "held: waiting for tier 0 to start")
    if tier0["state"] == "running": return Decision("pending", "held: tier 0 running")
    if tier0["state"] == "red": return _red_decision(runner, repo, snap, _selected_red(snap.check_runs, _event_by_run(snap.runs)))
    if blocking := [r for r in active if _blocks_head(r, snap.head_sha)]: return Decision("pending", _text(f"held: waiting for {blocking[0].get('url')}"))
    if deferred: return Decision("pending", "held: waiting for loop (OCR deferral)")
    if not can_release_heavy(tier0_verdict="green", active_review_live=False, same_head=snap.head_sha == snap.current_head_sha): return Decision(state=None)
    return _release_decision(runner, repo, snap)
def _loop_ran_since_deferral(snap: Snapshot) -> bool:
    loop_runs = [r for r in snap.runs if r.get("workflowName") == LOOP_WORKFLOW_NAME]
    return bool(loop_runs) if snap.deferral_created_at is None else any(str(r.get("createdAt") or "") >= snap.deferral_created_at for r in loop_runs)
def decide_release(runner: GhRunner, repo: str, snap: Snapshot, *, release_head: str | None = None) -> Decision:
    """Section 5.2 release rule for one PR head. Only red-check attempt lookups call gh."""
    if snap.head_sha != snap.current_head_sha:
        return Decision(state=None)
    if release_head is not None and _same_sha(release_head, snap.head_sha):
        return _release_decision(runner, repo, snap)
    active = [r for r in snap.runs if _is_active_review(r, snap.pr_number)]
    deferred = _deferral_names(snap.comments, snap.head_sha)
    decision = _hold_or_release(runner, repo, snap, active, deferred)
    return replace(
        decision,
        self_heal_loop=deferred
        and can_dispatch_review_lap(active_review_live=bool(active), same_head=snap.head_sha == snap.current_head_sha)
        and not _loop_ran_since_deferral(snap),
    )
def stack_layer_decision(*, top_number: int, top_state: str | None, linear: bool) -> Decision:
    if not linear: return Decision("pending", "stack not linear")
    return Decision("pending", f"waiting on stack top #{top_number}") if top_state is None else Decision(top_state, f"via stack top #{top_number}")
def stack_release_blockers(layers: Sequence[tuple[int, bool, bool]]) -> list[str]:
    return [msg for n, green, active in layers for msg in (*((f"#{n} tier-0 not green",) if not green else ()), *((f"#{n} review run active",) if active else ()))]
def stack_kwargs(runner: GhRunner, repo: str, prs: Sequence[dict[str, Any]], runs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    stacks = {}
    for pr in prs:
        text = runner(["api", f"repos/{repo}/pulls/{int(pr['number'])}"]).strip()
        if isinstance(stack := (json.loads(text) if text else {}).get("stack"), dict) and stack:
            stacks[int(pr["number"])] = stack
    if not stacks: return {}
    heads, kwargs = {int(pr["number"]): str(pr["headRefOid"]) for pr in prs}, {}
    for number, stack in stacks.items():
        members = [n for n, s in stacks.items() if s.get("number") == stack.get("number")]
        if (top := next((n for n in members if int(stacks[n]["position"]) == int(stacks[n]["size"])), None)) is None: continue
        if number == top:
            layers = []
            for n in members:
                if n != top:
                    try:
                        green = fetch_scope_verdict(runner, repo, n, heads[n]).state == "green"
                    except (GhError, ValueError, KeyError):
                        green = False
                    layers.append((n, green, any(_is_active_review(r, n) for r in runs)))
            if layers:
                kwargs[number] = {"stack_blockers": tuple(stack_release_blockers(layers))}
        else:
            top_status = fetch_last_status(runner, repo, heads[top])
            cmp_text = runner(["api", f"repos/{repo}/compare/{heads[number]}...{heads[top]}"]).strip()
            kwargs[number] = {"stack_mirror": stack_layer_decision(top_number=top, top_state=top_status[0] if top_status else None, linear=bool(cmp_text) and json.loads(cmp_text).get("status") in ("ahead", "identical"))}
    return kwargs
def run_gh(args: Sequence[str]) -> str:
    try:
        if (cached := gh_conditional.read(args)) is not None:
            return cached
    except gh_conditional.ReadError as error:
        raise GhError(str(error)) from error
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0: raise GhError(f"gh {' '.join(args[:2])} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout
def fetch_open_prs(runner: GhRunner, repo: str) -> list[dict[str, Any]]:
    return json.loads(runner(["pr", "list", "--repo", repo, "--state", "open", "--limit", "200", "--json", "number,headRefName,headRefOid,baseRefName,isDraft,isCrossRepository,labels"]))
def fetch_runs(runner: GhRunner, repo: str) -> list[dict[str, Any]]:
    runs = json.loads(runner(["run", "list", "--repo", repo, "--limit", "500", "--json", RUN_FIELDS]))
    seen = {int(r.get("databaseId") or 0) for r in runs if isinstance(r, dict)}
    for wf in HEAVY_WORKFLOWS:
        for run in json.loads(runner(["run", "list", "--repo", repo, "--workflow", wf, "--limit", "50", "--json", RUN_FIELDS])):
            if isinstance(run, dict) and (rid := int(run.get("databaseId") or 0)) not in seen:
                seen.add(rid)
                runs.append(run)
    return runs
def fetch_check_runs(runner: GhRunner, repo: str, sha: str) -> list[dict[str, Any]]:
    return paged_items(runner(["api", "--paginate", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"]), "check_runs")
def fetch_changed_files(runner: GhRunner, repo: str, number: int) -> list[str]:
    paths = [str(i["filename"]) for i in paged_items(runner(["api", "--paginate", f"repos/{repo}/pulls/{number}/files?per_page=100"]), None) if isinstance(i, dict) and i.get("filename")]
    if not paths: raise GhError(f"no changed files listed for PR #{number}")
    return paths
def fetch_workflow_runs(runner: GhRunner, repo: str, head: str) -> list[dict[str, Any]]:
    return [r for r in paged_items(runner(["api", "--paginate", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"]), "workflow_runs") if isinstance(r, dict)]
def fetch_scope_verdict(runner: GhRunner, repo: str, number: int, head: str, *, checks=None):
    expected = expected_identities(select_scope(fetch_changed_files(runner, repo, number), pull_request=True))
    return resolve_verdict(evaluated_sha=head, expected=expected, check_runs=fetch_check_runs(runner, repo, head) if checks is None else checks, workflow_runs=fetch_workflow_runs(runner, repo, head), pr_number=number)
def _pr_diff_is_empty(runner: GhRunner, repo: str, pr: dict[str, Any]) -> bool:
    base, head = str(pr.get("baseRefName") or ""), str(pr.get("headRefOid") or "")
    if not base or not head: return False
    files = (json.loads(text) if (text := runner(["api", f"repos/{repo}/compare/{base}...{head}"]).strip()) else {}).get("files")
    return isinstance(files, list) and not files
def fetch_comments(runner: GhRunner, repo: str, pr_number: int) -> list[dict[str, Any]]:
    return list(paged_items(runner(["api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"]), None))
def fetch_last_status(runner: GhRunner, repo: str, sha: str) -> tuple[str, str] | None:
    return next(((str(s.get("state")), str(s.get("description") or "")) for s in json.loads(runner(["api", f"repos/{repo}/commits/{sha}/statuses?per_page=100"])) if s.get("context") == STATUS_CONTEXT), None)
def fetch_current_head(runner: GhRunner, repo: str, pr_number: int) -> str:
    return runner(["pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid", "-q", ".headRefOid"]).strip()
def post_status(runner: GhRunner, repo: str, sha: str, state: str, description: str) -> None:
    runner(["api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}", "-f", f"context={STATUS_CONTEXT}", "-f", f"description={description}"])
def post_comment(runner: GhRunner, repo: str, pr_number: int, body: str) -> None:
    runner(["api", "-X", "POST", f"repos/{repo}/issues/{pr_number}/comments", "-f", f"body={body}"])
def dispatch_workflow(runner: GhRunner, repo: str, workflow: str, ref: str, inputs: dict[str, Any]) -> None:
    runner(["workflow", "run", workflow, "--repo", repo, "--ref", ref, *(a for k, v in inputs.items() for a in ("-f", f"{k}={v}"))])
def _lap_dispatched_since(runner: GhRunner, repo: str, workflow: str, pr_number: int, head: str) -> bool:
    raw = runner(["run", "list", "--repo", repo, "--workflow", workflow, "--limit", "50", "--json", RUN_FIELDS])
    fresh = [r for r in (json.loads(raw) if raw.strip() else []) if isinstance(r, dict)]
    return any(_run_is(r, "workflow_dispatch", HEAVY_WORKFLOWS[workflow], pr_number, head) and r.get("status") in ("queued", "in_progress") for r in fresh)
def _loop_lap_live(runner: GhRunner, repo: str, pr_number: int) -> bool:
    raw = runner(["run", "list", "--repo", repo, "--workflow", LOOP_WORKFLOW_FILE, "--limit", "50", "--json", RUN_FIELDS])
    for r in (json.loads(raw) if raw.strip() else []):
        if isinstance(r, dict) and r.get("status") in ("queued", "in_progress") and r.get("workflowName") == LOOP_WORKFLOW_NAME and (m := RUN_TITLE_RE.search(str(r.get("displayTitle") or ""))) and m.group(1) == str(pr_number): return True
    return False
def evaluate_pr(runner: GhRunner, repo: str, pr: dict[str, Any], runs: list[dict[str, Any]], *, release_head: str | None = None, dry_run: bool = False, stack_mirror: Decision | None = None, stack_blockers: Sequence[str] = ()) -> dict[str, Any]:
    number, head, branch = int(pr["number"]), str(pr["headRefOid"]), str(pr["headRefName"])
    pr_labels = {str(l.get("name")) for l in (pr.get("labels") or []) if isinstance(l, dict) and l.get("name")}
    if (pr_labels & BATCHED_LABELS) or (os.environ.get("HEAVY_REQUIRE_BATCH", "on").strip().casefold() != "off" and not (pr_labels & HEAVY_ELIGIBLE_LABELS)): return {"pr": number, "head": head, "state": None, "description": "", "release": False, "dispatch": [], "rerun_run_ids": [], "self_heal_loop": False, "regression": False, "status_posted": False, "regression_comment": False, "dry_run": dry_run, "batched": True}
    records = fetch_comments(runner, repo, number)
    comments = [str(i.get("body") or "") for i in records]
    base, checks, last_status = _repair_base_head(comments, head), fetch_check_runs(runner, repo, head), fetch_last_status(runner, repo, head)
    try:
        verdict = fetch_scope_verdict(runner, repo, number, head, checks=checks)
    except GhError as exc:
        if "no changed files" not in str(exc) or not _pr_diff_is_empty(runner, repo, pr): raise
        decision = Decision("success", "no changed files against the base branch", release=True)
    else:
        snap = Snapshot(pr_number=number, branch=branch, head_sha=head, current_head_sha=fetch_current_head(runner, repo, number), check_runs=checks, tier0=verdict, runs=runs, comments=comments, parent_check_runs=fetch_check_runs(runner, repo, base) if base else [], last_status=last_status, deferral_created_at=_deferral_created_at(records, head), inherit_heavy_evidence=True)
        decision = decide_release(runner, repo, snap, release_head=release_head)
        if stack_mirror is not None and decision.release:
            decision = stack_mirror
        elif stack_blockers and decision.release:
            decision = replace(decision, state="pending", description="held: stack layer " + "; ".join(stack_blockers), release=False, dispatch=(), rerun_run_ids=(), self_heal_loop=False)
    result: dict[str, Any] = {"pr": number, "head": head, "state": decision.state, "description": decision.description, "release": decision.release, "dispatch": list(decision.dispatch), "rerun_run_ids": list(decision.rerun_run_ids), "self_heal_loop": decision.self_heal_loop, "regression": decision.regression is not None, "status_posted": False, "regression_comment": False, "dry_run": dry_run}
    if decision.state is None: return {**result, "stale": True}
    if decision.state and (decision.state, decision.description) != last_status:
        result["status_posted"] = True
        if not dry_run:
            post_status(runner, repo, head, decision.state, decision.description)
    if decision.regression is not None and not any(REGRESSION_MARKER.format(head=head) in b for b in comments):
        result["regression_comment"] = True
        if not dry_run:
            post_comment(runner, repo, number, decision.regression.comment_body())
    if dry_run: return result
    for run_id in decision.rerun_run_ids:
        runner(["run", "rerun", str(run_id), "--failed", "--repo", repo])
    dispatch_errors, skipped = [], []
    for wf in decision.dispatch:
        if _lap_dispatched_since(runner, repo, wf, number, head):
            skipped.append(wf)
            continue
        try:
            dispatch_workflow(runner, repo, wf, HEAVY_DISPATCH_REF, {"pr_number": number, "head_sha": head, **({"gate": "heavy"} if wf == FOCUSED_WORKFLOW else {})})
        except GhError as exc:
            dispatch_errors.append(f"{wf}: {exc}")
    if skipped:
        result["dispatch_skipped"] = skipped
    if dispatch_errors:
        result["dispatch_error"] = "; ".join(dispatch_errors)
        if ("pending", desc := _text("held: heavy dispatch rejected; rebase the branch")) != last_status:
            post_status(runner, repo, head, "pending", desc)
    if decision.self_heal_loop and not _loop_lap_live(runner, repo, number):
        dispatch_workflow(runner, repo, LOOP_WORKFLOW_FILE, LOOP_DISPATCH_REF, {"pr_number": number, "rerun_scope": "failed", "head_sha": head})
    return result
def _apply_config(cfg: Config) -> None:
    global _CFG, STATUS_CONTEXT, FOCUSED_WORKFLOW, HEAVY_WORKFLOWS, AGGREGATE_JOB_NAMES
    global LOOP_WORKFLOW_NAME, LOOP_WORKFLOW_FILE, OCR_WORKFLOW_NAME, REVIEW_WORKFLOW_NAMES
    _CFG = cfg
    STATUS_CONTEXT = cfg.heavy_context
    FOCUSED_WORKFLOW = cfg.focused_workflow
    HEAVY_WORKFLOWS = dict(cfg.heavy_workflows)
    AGGREGATE_JOB_NAMES = dict(cfg.aggregate_job_names)
    LOOP_WORKFLOW_NAME, LOOP_WORKFLOW_FILE = cfg.repair_workflow_name, cfg.repair_workflow
    OCR_WORKFLOW_NAME, REVIEW_WORKFLOW_NAMES = cfg.ocr_workflow_name, frozenset({cfg.repair_workflow_name, cfg.ocr_workflow_name})
def main(argv: Sequence[str] | None = None, runner: GhRunner | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release or hold heavy PR validation per head.")
    parser.add_argument("--pr", type=int, default=None)
    parser.add_argument("--release-head", default=None)
    parser.add_argument("--repo", default=None)
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    _apply_config(load_config(args.repo_dir))
    gh = runner or run_gh
    try:
        repo = args.repo or os.environ.get("GITHUB_REPOSITORY") or gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()
        prs = [pr for pr in fetch_open_prs(gh, repo) if not pr.get("isDraft") and not pr.get("isCrossRepository") and (args.pr is None or int(pr["number"]) == args.pr)]
        own_run = os.environ.get("GITHUB_RUN_ID", "")
        runs = [r for r in fetch_runs(gh, repo) if not own_run or str(r.get("databaseId")) != own_run]
    except (GhError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 1
    status, per_pr = 0, stack_kwargs(gh, repo, prs, runs)
    for pr in prs:
        try:
            result = evaluate_pr(gh, repo, pr, runs, release_head=args.release_head, dry_run=args.dry_run, **per_pr.get(int(pr["number"]), {}))
        except (GhError, ValueError, KeyError) as exc:
            result, status = {"pr": pr.get("number"), "error": str(exc)}, 1
        print(json.dumps(result, sort_keys=True))
    return status
if __name__ == "__main__":
    sys.exit(main())
