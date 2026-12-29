"""User-level PR batching CLI (Rule B: one active batch PR per user with dock window)."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from gh_batch_merge import _pr_body as pr_body_lint
from gh_batch_merge import batch_bisect, ocr_findings, review_loop_state
from gh_batch_merge.batch_push_guard import BATCH_PUSH_MARKER
from gh_batch_merge.batch_sailed_runs import cancel_active_runs
from gh_batch_merge.config import Config, load_config

_DEFAULT_CFG = load_config()
DEFAULT_BASE, DEFAULT_MAX_BRANCHES, DEFAULT_WINDOW_MINUTES = "main", 4, 30
SAIL_GRACE_MINUTES, JOIN_GRACE_MINUTES, STATE_SCHEMA_VERSION = 10.0, 10.0, 1
COMMAND_TIMEOUT_SECONDS, WORKTREE_SETUP_TIMEOUT_SECONDS = 900, 4800
WORKTREE_SETUP_COMMAND: tuple[str, ...] = _DEFAULT_CFG.worktree_setup_cmd
FORMAL_ACCEPT_COMMAND: tuple[str, ...] = _DEFAULT_CFG.formal_accept_cmd
STALE_ADOPTION_MAX_AGE_S = 6 * 3600
MAX_SUBJECT, PUSH_DETAIL_LIMIT = 100, 2000
LABEL_BATCH, LABEL_QUEUED, LABEL_SAILED, LABEL_SOLO = "batch", "batch-queued", "batch-sailed", "batch-solo"
HOLD_LABELS = frozenset({"hold", "do-not-merge"})
ADVISORY_CHECKS = frozenset(_DEFAULT_CFG.advisory_checks)
PASSING_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
CLOSING_KEYWORD = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.IGNORECASE)
NO_CLOSING_REFS = "none: the member branches carry their own refs; this batch only merges them"
OCR_STATE_RE = re.compile(r'"last_reviewed_head":"([0-9a-f]{40})"')
OCR_FOUND_RE = re.compile(r"OpenCodeReview\*\*\s+found\s+\*\*([1-9]\d*)\*\*\s+issue\(s\)")
OCR_ACTIONABLE_SEVERITIES = frozenset({"critical", "high", "medium"})
REPAIR_HOLD_RE = re.compile(r"<!--\s*repair-report-hold\s+head=([0-9a-f]{7,40})\s*-->")
TRUSTED_BOT_LOGINS = frozenset(
    name for login in _DEFAULT_CFG.bot_logins for name in (login, login.removesuffix("[bot]"))
)
DOMAIN_RULE_ID = re.compile(r"\bDR-[A-Z0-9]+(?:-[A-Z0-9]+)+\b")
GUARDRAIL_EVIDENCE_TOKENS = ("no-api-change", "architecture:", "adr:", "architecture approval", "adr reviewed")
GUARDRAIL_BOILERPLATE_SUBSTRINGS = ("add a 'no-api-change:", "remediation:")
FORMAL_DRIFT_LINE = re.compile(r"^\s*([a-z0-9-]+): \S+ changed since ([0-9a-f]+)", re.M)
PUSH_FAILURE_LINE = re.compile(r"FAILED|FAIL |blocked from pushing|hook id:|exit code: |error: |rejected|AssertionError")
CommandRunner = Callable[[Sequence[str], Path | None], tuple[int, str, str]]

def _utc_now() -> datetime: return datetime.now(timezone.utc)
def _iso_now(now: datetime | None = None) -> str: return (now or _utc_now()).isoformat()
def _sanitize_slug(value: str) -> str: return re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-") or "user"
def _normalize_branch(branch: str) -> str: return branch.strip().removeprefix("origin/")

def _parse_iso(value: str) -> datetime | None:
    if not value: return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError: return None

def _default_run(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str, str]:
    timeout = WORKTREE_SETUP_TIMEOUT_SECONDS if WORKTREE_SETUP_COMMAND and tuple(cmd) == WORKTREE_SETUP_COMMAND else COMMAND_TIMEOUT_SECONDS
    proc = subprocess.run(list(cmd), cwd=str(cwd) if cwd is not None else None, capture_output=True, text=True, check=False, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr

def _gh_json(args: Sequence[str], repo_root: Path, run: CommandRunner, default: Any = None) -> tuple[int, Any, str]:
    rc, out, err = run(list(args), repo_root)
    if rc != 0 or not out.strip(): return rc, default, err
    try: return rc, json.loads(out), err
    except json.JSONDecodeError: return rc, default, err

@dataclass
class DockEntry:
    branch: str; sha: str; title: str; enqueued_at: str
    reviewed: ReviewedRevision | None = None

@dataclass
class ActiveBatch:
    branch: str; pr_number: int | None; pr_url: str; opened_at: str
    last_join_at: str | None = None
    members: list[DockEntry] = field(default_factory=list)
    fix_forwards: list[DockEntry] = field(default_factory=list)

@dataclass
class BatchState:
    schema_version: int = STATE_SCHEMA_VERSION; user: str = ""; base: str = DEFAULT_BASE
    max_branches: int = DEFAULT_MAX_BRANCHES; window_minutes: int = DEFAULT_WINDOW_MINUTES
    active_batch: ActiveBatch | None = None
    dock: list[DockEntry] = field(default_factory=list)
    last_landed_at: str | None = None
    def to_dict(self) -> dict[str, Any]: return asdict(self)
    @classmethod
    def from_dict(cls, data: dict[str, Any], *, user: str, base: str, max_branches: int, window_minutes: int) -> BatchState:
        raw_active, active = data.get("active_batch"), None
        if isinstance(raw_active, dict):
            active = ActiveBatch(
                branch=str(raw_active.get("branch") or ""),
                pr_number=int(raw_active["pr_number"]) if raw_active.get("pr_number") is not None else None,
                pr_url=str(raw_active.get("pr_url") or ""), opened_at=str(raw_active.get("opened_at") or ""),
                last_join_at=str(raw_active["last_join_at"]) if raw_active.get("last_join_at") else None,
                members=[_dock_entry_from_dict(m) for m in (raw_active.get("members") or []) if isinstance(m, dict)],
                fix_forwards=[_dock_entry_from_dict(m) for m in (raw_active.get("fix_forwards") or []) if isinstance(m, dict)],
            )
        return cls(
            schema_version=int(data.get("schema_version") or STATE_SCHEMA_VERSION), user=str(data.get("user") or user),
            base=str(data.get("base") or base), max_branches=int(data.get("max_branches") or max_branches),
            window_minutes=int(data.get("window_minutes") or window_minutes), active_batch=active,
            dock=[_dock_entry_from_dict(m) for m in (data.get("dock") or []) if isinstance(m, dict)],
            last_landed_at=str(data["last_landed_at"]) if data.get("last_landed_at") else None,
        )

@dataclass(frozen=True)
class ReviewedRevision:
    number: int; base: str; sha: str; repo: str = ""; review_head: str = ""

def _reviewed_revision_from_dict(raw: Any) -> ReviewedRevision | None:
    if not isinstance(raw, Mapping): return None
    number, base, sha = raw.get("number"), raw.get("base"), raw.get("sha")
    if not isinstance(number, int) or number <= 0 or not isinstance(base, str) or not base or not isinstance(sha, str) or not sha:
        return None
    return ReviewedRevision(
        number=number, base=_normalize_branch(base), sha=sha,
        repo=str(raw.get("repo") or ""), review_head=str(raw.get("review_head") or ""),
    )

def _dock_entry_from_dict(raw: Mapping[str, Any]) -> DockEntry:
    data = dict(raw)
    data["reviewed"] = _reviewed_revision_from_dict(data.get("reviewed"))
    return DockEntry(branch=str(data.get("branch") or ""), sha=str(data.get("sha") or ""), title=str(data.get("title") or ""), enqueued_at=str(data.get("enqueued_at") or ""), reviewed=data["reviewed"])

@dataclass(frozen=True)
class SailDecision:
    should_sail: bool; reason: str; dock_count: int; max_branches: int
    oldest_age_minutes: float | None; window_minutes: int; join_active: bool = False

def resolve_user(explicit: str | None = None) -> str:
    for candidate in (explicit, os.environ.get("USER_BATCH_OWNER"), os.environ.get("GITHUB_USER")):
        if candidate and candidate.strip(): return _sanitize_slug(candidate)
    return _sanitize_slug(getpass.getuser())

def _prepare_worktree_runtime(worktree_dir: Path, run: CommandRunner, *, config: Config | None = None) -> None:
    cmd = config.worktree_setup_cmd if config is not None else WORKTREE_SETUP_COMMAND
    if not cmd:
        return
    try: rc, out, err = run(list(cmd), worktree_dir)
    except subprocess.TimeoutExpired as exc: raise RuntimeError(f"worktree setup timed out in {worktree_dir}") from exc
    if rc != 0: raise RuntimeError(f"worktree setup failed in {worktree_dir}: {((out + err).strip())[-PUSH_DETAIL_LIMIT:]}")

def resolve_state_path(repo_root: Path, user: str, explicit_state: Path | None = None, run: CommandRunner = _default_run) -> Path:
    if explicit_state is not None: return explicit_state
    rc, stdout, _ = run(["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"], None)
    if rc == 0 and stdout.strip():
        common = Path(stdout.strip())
        if not common.is_absolute(): common = (repo_root / common).resolve()
        return common / "user-batch" / f"{_sanitize_slug(user)}.json"
    return repo_root / ".git" / "user-batch" / f"{_sanitize_slug(user)}.json"

@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(path.suffix + ".lock"), "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try: yield
        finally: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

def load_state(path: Path, *, user: str, base: str = DEFAULT_BASE, max_branches: int = DEFAULT_MAX_BRANCHES, window_minutes: int = DEFAULT_WINDOW_MINUTES) -> BatchState:
    if not path.is_file(): return BatchState(user=user, base=base, max_branches=max_branches, window_minutes=window_minutes)
    try: raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc: raise RuntimeError(f"corrupt batch state file {path}: {exc}") from exc
    if not isinstance(raw, dict): raise RuntimeError(f"invalid batch state file {path}: expected JSON object")
    return BatchState.from_dict(raw, user=user, base=base, max_branches=max_branches, window_minutes=window_minutes)

def save_state(path: Path, state: BatchState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as tmp:
        tmp.write(json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n")
        tmp_path = Path(tmp.name)
    try: os.replace(tmp_path, path)
    except OSError: tmp_path.unlink(missing_ok=True); raise

def evaluate_rule_b(state: BatchState, *, now: datetime | None = None, force: bool = False) -> SailDecision:
    current = now or _utc_now()
    dock_count = len(state.dock)
    if state.active_batch is not None:
        ref = f"PR #{state.active_batch.pr_number}" if state.active_batch.pr_number else state.active_batch.branch
        return SailDecision(
            should_sail=False,
            reason=f"active batch {ref} is still open; new branches wait on dock ({dock_count} queued)",
            dock_count=dock_count,
            max_branches=state.max_branches,
            oldest_age_minutes=None,
            window_minutes=state.window_minutes,
        )
    if dock_count == 0:
        return SailDecision(
            should_sail=False,
            reason="dock is empty",
            dock_count=0,
            max_branches=state.max_branches,
            oldest_age_minutes=None,
            window_minutes=state.window_minutes,
        )
    oldest_dt = min((dt for entry in state.dock if (dt := _parse_iso(entry.enqueued_at)) is not None), default=current)
    window_anchor = _parse_iso(state.last_landed_at) if state.last_landed_at else None
    age_minutes = max(0.0, (current - (window_anchor or oldest_dt)).total_seconds() / 60.0)
    if force:
        return SailDecision(
            should_sail=True,
            reason=f"forced sail with {dock_count} branch(es)",
            dock_count=dock_count,
            max_branches=state.max_branches,
            oldest_age_minutes=round(age_minutes, 1),
            window_minutes=state.window_minutes,
        )
    if dock_count >= state.max_branches:
        newest_dt = max((dt for entry in state.dock if (dt := _parse_iso(entry.enqueued_at)) is not None), default=current)
        newest_age = max(0.0, (current - newest_dt).total_seconds() / 60.0)
        if newest_age < SAIL_GRACE_MINUTES:
            remaining = SAIL_GRACE_MINUTES - newest_age
            return SailDecision(
                should_sail=False,
                reason=(
                    f"threshold reached ({dock_count}/{state.max_branches} branches) but holding the "
                    f"sail grace window {remaining:.1f}m so branches that go ready now still join"
                ),
                dock_count=dock_count,
                max_branches=state.max_branches,
                oldest_age_minutes=round(age_minutes, 1),
                window_minutes=state.window_minutes,
            )
        return SailDecision(
            should_sail=True,
            reason=f"dock reached threshold ({dock_count}/{state.max_branches} branches, grace elapsed)",
            dock_count=dock_count,
            max_branches=state.max_branches,
            oldest_age_minutes=round(age_minutes, 1),
            window_minutes=state.window_minutes,
        )
    if age_minutes >= state.window_minutes:
        return SailDecision(
            should_sail=True,
            reason=f"dock window elapsed ({age_minutes:.1f}m >= {state.window_minutes}m) with {dock_count} branch(es)",
            dock_count=dock_count,
            max_branches=state.max_branches,
            oldest_age_minutes=round(age_minutes, 1),
            window_minutes=state.window_minutes,
        )
    remaining = max(0.0, state.window_minutes - age_minutes)
    return SailDecision(
        should_sail=False,
        reason=f"waiting on dock: {dock_count}/{state.max_branches} branches, {remaining:.1f}m left in {state.window_minutes}m window",
        dock_count=dock_count,
        max_branches=state.max_branches,
        oldest_age_minutes=round(age_minutes, 1),
        window_minutes=state.window_minutes,
    )

def _close_member_pr(number: int, batch_pr: int | None, repo_root: Path, run: CommandRunner) -> str:
    comment = f"Landed in batch PR #{batch_pr}." if batch_pr else "Landed in batch PR."
    rc, _, err = run(["gh", "pr", "close", str(number), "--comment", comment], repo_root)
    return "" if rc == 0 else f"gh pr close {number} failed: {err.strip()[:200]}"

def _remote_tip(branch: str, repo_root: Path, run: CommandRunner) -> str:
    branch = _normalize_branch(branch)
    if run(["git", "-C", str(repo_root), "fetch", "origin", branch], None)[0] != 0: return ""
    rc, out, _ = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"origin/{branch}^{{commit}}"], None)
    return out.strip() if rc == 0 else ""

def _landed_contents(tip: str, base: str, repo_root: Path, run: CommandRunner) -> bool:
    if not tip: return False
    def git(*args: str) -> tuple[int, str]:
        rc, out, _ = run(["git", "-C", str(repo_root), *args], None)
        return rc, out.strip()
    rc_base, base_tree = git("rev-parse", "--verify", f"origin/{base}^{{tree}}")
    rc_tip, resolved = git("rev-parse", "--verify", tip)
    if rc_base != 0 or rc_tip != 0 or not base_tree or resolved != tip or resolved == base_tree: return False
    if git("merge-base", "--is-ancestor", tip, f"origin/{base}")[0] == 0: return True
    rc, tree = git("merge-tree", "--write-tree", "--no-messages", f"origin/{base}", tip)
    return rc == 0 and tree == base_tree

@dataclass(frozen=True)
class ReconcileOutcome:
    status: str
    error: str = ""

    @property
    def confirmed(self) -> bool:
        return self.status in {"reconciled", "already_closed"}

    def as_dict(self) -> dict[str, str]:
        return {"status": self.status, **({"error": self.error} if self.error else {})}


def _reconcile_landed_member(member: DockEntry, tip: str, base: str, repo_root: Path, run: CommandRunner, *, batch_pr: int | None = None) -> ReconcileOutcome:
    branch, repo = _normalize_branch(member.branch), _resolve_github_repo(repo_root, run)
    if not repo:
        return ReconcileOutcome("unconfirmed", "repository identity unknown")
    rc, payload, err = _gh_json(["gh", "pr", "list", "--state", "all", "--head", branch, "--limit", "3", "--json", "number,state,headRefOid,baseRefName,labels"], repo_root, run, None)
    if rc != 0 or not isinstance(payload, list):
        return ReconcileOutcome("unconfirmed", f"PR lookup failed for {branch}: {err.strip()[:200] or 'no JSON payload'}")
    if len(payload) != 1 or not isinstance(payload[0], dict):
        return ReconcileOutcome("unconfirmed", f"expected one PR for {branch}, found {len(payload)}")
    pr, number = payload[0], payload[0].get("number")
    if not isinstance(number, int):
        return ReconcileOutcome("unconfirmed", f"PR number missing for {branch}")
    if _normalize_branch(str(pr.get("baseRefName") or "")) != base:
        return ReconcileOutcome("unconfirmed", f"PR #{number} targets {pr.get('baseRefName') or 'unknown'}, expected {base}")
    head = str(pr.get("headRefOid") or "")
    if head != tip:
        return ReconcileOutcome("unconfirmed", f"PR #{number} head {head[:10]} is not the landed tip {tip[:10]}")
    identity = member.reviewed
    if identity is not None:
        blocker = _repo_identity_blocker(identity, repo)
        if blocker:
            return ReconcileOutcome("unconfirmed", blocker)
        if identity.number != number or identity.base != base:
            return ReconcileOutcome("unconfirmed", f"PR #{number} does not match the reviewed revision")
    errors: list[str] = []
    labels = _labels_of(pr)
    if LABEL_SAILED in labels:
        errors.append(_label_pr(number, LABEL_SAILED, False, repo_root, run))
    if LABEL_QUEUED in labels:
        errors.append(_label_pr(number, LABEL_QUEUED, False, repo_root, run))
    state = (str(pr.get("state") or "") or "OPEN").upper()
    already_closed = state in {"CLOSED", "MERGED"}
    if not already_closed:
        if state != "OPEN":
            return ReconcileOutcome("unconfirmed", f"PR #{number} state is unknown: {state}")
        errors.append(_close_member_pr(number, batch_pr, repo_root, run))
    errors = [error for error in errors if error]
    if errors:
        return ReconcileOutcome("unconfirmed", "; ".join(errors))
    return ReconcileOutcome("already_closed" if already_closed else "reconciled")
def _landed_on_base(revision: str, batch_head: str, merge_commit: str, base: str, repo_root: Path, run: CommandRunner) -> bool:
    def git(*args: str) -> tuple[int, str]:
        rc, out, _ = run(["git", "-C", str(repo_root), *args], None)
        return rc, out.strip()
    if git("merge-base", "--is-ancestor", revision, f"origin/{base}")[0] == 0: return True
    if not batch_head or not merge_commit: return False
    if git("merge-base", "--is-ancestor", revision, batch_head)[0] != 0: return False
    if git("merge-base", "--is-ancestor", merge_commit, f"origin/{base}")[0] != 0: return False
    rc_parent, parent = git("rev-parse", f"{merge_commit}^")
    rc_base, batch_base = git("merge-base", batch_head, parent)
    if rc_parent != 0 or rc_base != 0 or not parent or not batch_base: return False
    def delta(first: str, second: str) -> str | None:
        rc, out, _ = run(["git", "-C", str(repo_root), "diff", "--binary", "--no-renames", first, second], None)
        return out.strip() if rc == 0 else None
    batch_delta, squash_delta = delta(batch_base, batch_head), delta(parent, merge_commit)
    return batch_delta is not None and squash_delta is not None and batch_delta == squash_delta

def _repo_identity_blocker(identity: ReviewedRevision | None, repo: str | None) -> str | None:
    if not repo: return "repository identity unknown"
    if identity is None or not identity.repo: return "reviewed repository identity missing"
    if identity.repo != repo: return f"PR repository changed (recorded {identity.repo}, found {repo})"
    return None

def _member_identity_blocker(entry: DockEntry, detail: Mapping[str, Any], *, number: int, repo: str | None) -> str | None:
    identity = entry.reviewed
    if identity is None: return "reviewed identity missing"
    if repo_blocker := _repo_identity_blocker(identity, repo): return repo_blocker
    if not identity.review_head: return "review receipt head missing"
    if identity.review_head != identity.sha: return f"review receipt head mismatch (recorded {identity.review_head[:10]}, head {identity.sha[:10]})"
    if identity.number != number: return f"PR identity changed (recorded #{identity.number}, open PR #{number})"
    detail_number = detail.get("number")
    if isinstance(detail_number, int) and detail_number != number: return f"PR identity changed (recorded #{number}, found #{detail_number})"
    base = _normalize_branch(str(detail.get("baseRefName") or ""))
    if base != identity.base: return f"PR #{number} targets {base or 'unknown'}, recorded base was {identity.base}"
    return _reviewed_revision_blocker(detail, revision=identity.sha, receipt=identity)

def refresh_active_batch(state: BatchState, *, repo_root: Path, run: CommandRunner = _default_run) -> str | None:
    if state.active_batch is None or state.active_batch.pr_number is None:
        return None
    active = state.active_batch
    repo = _resolve_github_repo(repo_root, run)
    if not repo:
        return "UNKNOWN"
    rc, stdout, _ = run(
        ["gh", "pr", "view", str(active.pr_number), "--json", "state,mergedAt,url,headRefOid,mergeCommit"],
        repo_root,
    )
    if rc != 0 or not stdout.strip():
        return "UNKNOWN"
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return "UNKNOWN"
    pr_state = str(payload.get("state") or "UNKNOWN").upper()
    if pr_state not in {"MERGED", "CLOSED"}:
        return pr_state
    if pr_state == "MERGED" and run(["git", "-C", str(repo_root), "fetch", "origin", state.base], None)[0] != 0:
        return "UNKNOWN"
    merge_commit = payload.get("mergeCommit")
    merge_oid = str(merge_commit.get("oid") or "") if isinstance(merge_commit, dict) else ""
    batch_head = str(payload.get("headRefOid") or "")
    entries = [*active.members, *active.fix_forwards]
    requeue: list[DockEntry] = []
    for branch in dict.fromkeys(_normalize_branch(e.branch) for e in entries):
        branch_entries = [e for e in entries if _normalize_branch(e.branch) == branch]
        last = branch_entries[-1]
        member_pr = _pr_number_for_branch(branch, repo_root, run)
        if member_pr is None:
            continue
        v_rc, detail, v_err = _gh_json(["gh", "pr", "view", str(member_pr), "--json", "headRefOid,baseRefName,labels,statusCheckRollup,comments,reviewDecision"], repo_root, run, None)
        if v_rc != 0 or not isinstance(detail, dict):
            raise RuntimeError(f"refusing to close member PR #{member_pr}: review evidence lookup failed: {v_err.strip()[:120]}")
        head = str(detail.get("headRefOid") or "")
        identity = last.reviewed
        identity_matches_pr = identity is not None and identity.number == member_pr and head == identity.sha
        landed = pr_state == "MERGED" and (_landed_on_base(identity.sha, batch_head, merge_oid, state.base, repo_root, run) if identity_matches_pr else _landed_contents(head, state.base, repo_root, run))
        labels = _labels_of(detail)
        if landed:
            blocker = _member_identity_blocker(last, detail, number=member_pr, repo=repo) if identity is not None else ("" if _normalize_branch(str(detail.get("baseRefName") or "")) == state.base else f"PR #{member_pr} targets {detail.get('baseRefName') or 'unknown'}, recorded base was {state.base}")
            blocker = blocker or None
            if blocker is not None:
                label_errors = [error for label in (LABEL_SAILED, LABEL_QUEUED) if label in labels and (error := _label_pr(member_pr, label, False, repo_root, run))]
                print(f"member PR #{member_pr} landed in batch PR #{active.pr_number} but remains open: {blocker}" + (f"; {'; '.join(label_errors)}" if label_errors else ""), file=sys.stderr, flush=True)
                if label_errors:
                    requeue_sha = identity.sha if identity_matches_pr else last.sha
                    requeue.append(DockEntry(branch=branch, sha=requeue_sha, title=last.title, enqueued_at=last.enqueued_at, reviewed=last.reviewed))
                continue
            label_errors = [error for label in (LABEL_SAILED, LABEL_QUEUED) if label in labels and (error := _label_pr(member_pr, label, False, repo_root, run))]
            close_error = _close_member_pr(member_pr, active.pr_number, repo_root, run)
            errors = [error for error in [*label_errors, close_error] if error]
            if errors:
                print(f"member PR #{member_pr} landed in batch PR #{active.pr_number} but reconciliation unconfirmed: {'; '.join(errors)}", file=sys.stderr, flush=True)
                requeue_sha = identity.sha if identity_matches_pr else last.sha
                requeue.append(DockEntry(branch=branch, sha=requeue_sha, title=last.title, enqueued_at=last.enqueued_at, reviewed=last.reviewed))
            continue
        requeue_sha = identity.sha if identity_matches_pr else last.sha
        requeue.append(DockEntry(branch=branch, sha=requeue_sha, title=last.title, enqueued_at=last.enqueued_at))
        if LABEL_SAILED in labels: _label_pr(member_pr, LABEL_SAILED, False, repo_root, run)
        if LABEL_QUEUED not in labels: _label_pr(member_pr, LABEL_QUEUED, True, repo_root, run)
    if pr_state == "MERGED":
        state.last_landed_at = str(payload.get("mergedAt") or _iso_now())
    docked = {_normalize_branch(e.branch) for e in state.dock}
    state.dock.extend(e for e in requeue if _normalize_branch(e.branch) not in docked)
    state.active_batch = None
    return pr_state

def _resolve_branch_info(repo_root: Path, branch: str | None, run: CommandRunner) -> tuple[str, str, str]:
    resolved_branch = branch
    if not resolved_branch:
        rc, out, err = run(["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"], None)
        if rc != 0 or not out.strip() or out.strip() == "HEAD": raise RuntimeError(f"cannot determine current branch: {err.strip()}")
        resolved_branch = out.strip()
    canonical_branch = _normalize_branch(resolved_branch)
    rc, origin_out, _ = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"origin/{canonical_branch}^{{commit}}"], None)
    if rc == 0 and origin_out.strip(): sha = origin_out.strip()
    else:
        rc, sha_out, sha_err = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"{resolved_branch}^{{commit}}"], None)
        if rc != 0 or not sha_out.strip(): raise RuntimeError(f"unknown branch {resolved_branch!r}: {sha_err.strip()}")
        sha = sha_out.strip()
    rc, title_out, _ = run(["git", "-C", str(repo_root), "log", "-1", "--format=%s", sha], None)
    return canonical_branch, sha, (title_out.strip() if rc == 0 and title_out.strip() else canonical_branch)

def enqueue_branch(state: BatchState, *, repo_root: Path, branch: str | None = None, title: str | None = None, now: datetime | None = None, run: CommandRunner = _default_run) -> DockEntry:
    resolved_branch, sha, commit_title = _resolve_branch_info(repo_root, branch, run)
    if resolved_branch == state.base or resolved_branch.startswith("batch/"):
        raise ValueError(f"refusing to enqueue base or batch branch {resolved_branch!r}")
    if state.active_batch is not None and any(_normalize_branch(m.branch) == resolved_branch for m in state.active_batch.members):
        raise ValueError(f"branch {resolved_branch!r} is already sailing in active batch PR #{state.active_batch.pr_number}")
    final_title = (title or commit_title).strip()
    for existing in state.dock:
        if _normalize_branch(existing.branch) == resolved_branch:
            if existing.sha != sha: existing.reviewed = None
            existing.branch, existing.sha, existing.title = resolved_branch, sha, final_title
            return existing
    entry = DockEntry(branch=resolved_branch, sha=sha, title=final_title, enqueued_at=_iso_now(now))
    state.dock.append(entry)
    return entry

def _pr_labels(number: int, repo_root: Path, run: CommandRunner) -> set[str]:
    _, payload, _ = _gh_json(["gh", "pr", "view", str(number), "--json", "labels"], repo_root, run, {})
    labels = payload.get("labels") if isinstance(payload, dict) else None
    return {item["name"] for item in labels if isinstance(item, dict) and isinstance(item.get("name"), str)} if isinstance(labels, list) else set()

def _list_open_prs_with_label(label: str, repo_root: Path, run: CommandRunner) -> list[int]:
    _, items, _ = _gh_json(["gh", "pr", "list", "--state", "open", "--label", label, "--json", "number"], repo_root, run, [])
    return [item["number"] for item in items if isinstance(item, dict) and isinstance(item.get("number"), int)] if isinstance(items, list) else []

def _open_pr_snapshot(repo_root: Path, run: CommandRunner) -> list[dict[str, Any]] | None:
    rc, items, _ = _gh_json(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,headRefName,headRefOid,baseRefName,labels,statusCheckRollup,comments,reviewDecision"], repo_root, run, None)
    if rc != 0 or not isinstance(items, list): return None
    valid = [item for item in items if isinstance(item, dict) and isinstance(item.get("number"), int)]
    return None if (valid and not all("labels" in item and "headRefName" in item for item in valid)) else valid

def reconcile_labels(state: BatchState, *, repo_root: Path, run: CommandRunner, dry_run: bool = False) -> list[str]:
    problems: list[str] = []
    repo = _resolve_github_repo(repo_root, run)
    if not repo:
        return ["label reconcile skipped: repository identity unknown; labels left unchanged"]
    snapshot = _open_pr_snapshot(repo_root, run)
    if snapshot is not None:
        by_number: dict[int, set[str]] = {}
        by_branch: dict[str, int] = {}
        by_item: dict[int, dict[str, Any]] = {}
        duplicated: set[str] = set()
        for item in snapshot:
            num = int(item["number"])
            labels = {
                str(lb["name"])
                for lb in (item.get("labels") or [])
                if isinstance(lb, dict) and isinstance(lb.get("name"), str)
            }
            by_number[num] = labels
            by_item[num] = item
            branch_name = _normalize_branch(str(item.get("headRefName") or ""))
            if branch_name in by_branch:
                duplicated.add(branch_name)
            elif branch_name:
                by_branch[branch_name] = num
        tracked = {_normalize_branch(e.branch) for e in (*state.dock, *(state.active_batch.members + state.active_batch.fix_forwards if state.active_batch else []))}
        if clash := sorted(duplicated & tracked):
            return [f"label reconcile skipped: open PRs share head {clash[0]}; labels left unchanged"]
        sailed: set[int] = set()
        blocked: set[int] = set()
        if state.active_batch is not None:
            if state.active_batch.pr_number is not None:
                number = state.active_batch.pr_number
                current = by_number.get(number)
                if current is not None and LABEL_BATCH not in current:
                    problems.append(_label_fix(number, LABEL_BATCH, True, repo_root, run, dry_run))
            active_entries = [*state.active_batch.members, *state.active_batch.fix_forwards]
            for branch_name in dict.fromkeys(_normalize_branch(e.branch) for e in active_entries):
                entry = [e for e in active_entries if _normalize_branch(e.branch) == branch_name][-1]
                number = by_branch.get(branch_name)
                if number is None:
                    continue
                item = by_item.get(number, {})
                blocker = _member_identity_blocker(entry, item, number=number, repo=repo)
                if blocker:
                    blocked.add(number)
                    problems.append(f"refusing batch-sailed for #{number}: {blocker}")
                    if LABEL_SAILED in by_number.get(number, set()):
                        problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
                    continue
                sailed.add(number)
                current = by_number.get(number, set())
                if LABEL_SAILED not in current:
                    problems.append(_label_fix(number, LABEL_SAILED, True, repo_root, run, dry_run))
                if LABEL_QUEUED in current:
                    problems.append(_label_fix(number, LABEL_QUEUED, False, repo_root, run, dry_run))
        docked: set[int] = set()
        for entry in state.dock:
            number = by_branch.get(_normalize_branch(entry.branch))
            if number is None or number in sailed:
                continue
            docked.add(number)
            current = by_number.get(number, set())
            if LABEL_QUEUED not in current:
                problems.append(_label_fix(number, LABEL_QUEUED, True, repo_root, run, dry_run))
            if LABEL_SAILED in current:
                problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
        for number, current in by_number.items():
            if number in blocked:
                continue
            if LABEL_QUEUED in current and number not in docked and number not in sailed:
                problems.append(_label_fix(number, LABEL_QUEUED, False, repo_root, run, dry_run))
            if LABEL_SAILED in current and number not in sailed:
                problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
        return problems
    sailed = set()
    blocked = set()
    if state.active_batch is not None:
        if state.active_batch.pr_number is not None:
            number = state.active_batch.pr_number
            if LABEL_BATCH not in _pr_labels(number, repo_root, run):
                problems.append(_label_fix(number, LABEL_BATCH, True, repo_root, run, dry_run))
        active_entries = [*state.active_batch.members, *state.active_batch.fix_forwards]
        for branch_name in dict.fromkeys(_normalize_branch(e.branch) for e in active_entries):
            entry = [e for e in active_entries if _normalize_branch(e.branch) == branch_name][-1]
            number, looked_up = _lookup_pr_number(branch_name, repo_root, run)
            if not looked_up:
                return [*problems, f"label reconcile skipped: gh could not look up the PR for {branch_name}; labels left unchanged"]
            if number is None:
                continue
            v_rc, detail, _ = _gh_json(["gh", "pr", "view", str(number), "--json", "headRefOid,baseRefName,labels,statusCheckRollup,comments,reviewDecision"], repo_root, run, None)
            if v_rc != 0 or not isinstance(detail, dict):
                return [*problems, f"label reconcile skipped: gh could not load review evidence for #{number}; labels left unchanged"]
            blocker = _member_identity_blocker(entry, detail, number=number, repo=repo)
            if blocker:
                blocked.add(number)
                problems.append(f"refusing batch-sailed for #{number}: {blocker}")
                if LABEL_SAILED in _labels_of(detail):
                    problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
                continue
            sailed.add(number)
            current = _labels_of(detail)
            if LABEL_SAILED not in current:
                problems.append(_label_fix(number, LABEL_SAILED, True, repo_root, run, dry_run))
            if LABEL_QUEUED in current:
                problems.append(_label_fix(number, LABEL_QUEUED, False, repo_root, run, dry_run))
    docked = set()
    for entry in state.dock:
        number, looked_up = _lookup_pr_number(entry.branch, repo_root, run)
        if not looked_up:
            return [*problems, f"label reconcile skipped: gh could not look up the PR for {entry.branch}; labels left unchanged"]
        if number is None or number in sailed:
            continue
        docked.add(number)
        current = _pr_labels(number, repo_root, run)
        if LABEL_QUEUED not in current:
            problems.append(_label_fix(number, LABEL_QUEUED, True, repo_root, run, dry_run))
        if LABEL_SAILED in current:
            problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
    for number in _list_open_prs_with_label(LABEL_QUEUED, repo_root, run):
        if number not in docked and number not in blocked:
            problems.append(_label_fix(number, LABEL_QUEUED, False, repo_root, run, dry_run))
    for number in _list_open_prs_with_label(LABEL_SAILED, repo_root, run):
        if number not in sailed and number not in blocked:
            problems.append(_label_fix(number, LABEL_SAILED, False, repo_root, run, dry_run))
    return problems

def _lookup_pr_number(branch: str, repo_root: Path, run: CommandRunner) -> tuple[int | None, bool]:
    rc, out, _ = run(["gh", "pr", "list", "--state", "open", "--head", branch.removeprefix("origin/"), "--json", "number", "--limit", "2"], repo_root)
    if rc != 0 or not out.strip(): return None, False
    try: items = json.loads(out)
    except json.JSONDecodeError: return None, False
    if not isinstance(items, list): return None, False
    if not items: return None, True
    if len(items) == 1 and isinstance(items[0], dict) and isinstance(items[0].get("number"), int): return items[0]["number"], True
    return None, False

def _pr_number_for_branch(branch: str, repo_root: Path, run: CommandRunner) -> int | None:
    number, looked_up = _lookup_pr_number(branch, repo_root, run)
    if not looked_up: raise RuntimeError(f"PR lookup failed or ambiguous for {branch}; batch state left unchanged")
    return number

def _label_fix(number: int, label: str, add: bool, repo_root: Path, run: CommandRunner, dry_run: bool) -> str:
    verb, done, prep = ("add", "added", "to") if add else ("remove", "removed", "from")
    return f"would {verb} {label} {prep} #{number}" if dry_run else (_label_pr(number, label, add, repo_root, run) or f"{done} {label} {prep} #{number}")

def _label_pr(number: int, label: str, add: bool, repo_root: Path, run: CommandRunner) -> str:
    action = "--add-label" if add else "--remove-label"
    rc, _, err = run(["gh", "pr", "edit", str(number), action, label], repo_root)
    return "" if rc == 0 else f"gh pr edit {number} {action} {label} failed: {err.strip()[:200]}"

def _sync_member_labels(members: Sequence[DockEntry], reviewed: Mapping[str, ReviewedRevision], base: str, repo_root: Path, run: CommandRunner, *, approved_bases: Sequence[str] = ()) -> tuple[list[int], list[str]]:
    sailed_prs: list[int] = []
    errors: list[str] = []
    for member in members:
        current, blocker = _verify_member_revision(member.branch, member.sha, base, repo_root, run, allow_move=False, approved_bases=approved_bases, expected=member.reviewed)
        if current is None:
            errors.append(f"{member.branch} not labeled batch-sailed: {blocker}")
            continue
        if reviewed.get(_normalize_branch(member.branch)) != current:
            errors.append(f"{member.branch} not labeled batch-sailed: PR identity changed since merge (#{current.number})")
            continue
        sailed_prs.append(current.number)
        _label_pr(current.number, LABEL_SAILED, True, repo_root, run)
        _label_pr(current.number, LABEL_QUEUED, False, repo_root, run)
    return sailed_prs, errors

def drop_branch(state: BatchState, branch: str) -> bool:
    target, before = _normalize_branch(branch), len(state.dock)
    state.dock = [entry for entry in state.dock if _normalize_branch(entry.branch) != target]
    return len(state.dock) < before

def prune_closed_dock_branches(state: BatchState, *, repo_root: Path, run: CommandRunner = _default_run) -> list[str]:
    removed: list[str] = []
    for entry in list(state.dock):
        branch = _normalize_branch(entry.branch)
        rc, payload, _ = _gh_json(["gh", "pr", "list", "--state", "all", "--head", branch, "--json", "number,state", "--limit", "1"], repo_root, run, [])
        if rc != 0 or not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            continue
        if str(payload[0].get("state") or "").upper() in {"MERGED", "CLOSED"}:
            state.dock = [item for item in state.dock if _normalize_branch(item.branch) != branch]
            removed.append(branch)
    return removed


def _resolve_github_repo(repo_root: Path, run: CommandRunner) -> str | None:
    rc, out, _ = run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], repo_root)
    if rc != 0:
        return None
    repo = out.strip()
    if repo.count("/") != 1 or any(not part for part in repo.split("/")):
        return None
    return repo


def _cancel_sailed_runs(numbers: Sequence[int], repo_root: Path, run: CommandRunner, *, repo: str | None = None) -> None:
    if not numbers:
        return
    target_repo = repo if repo is not None else _resolve_github_repo(repo_root, run)
    if not target_repo:
        return

    def gh(args: Sequence[str]) -> str:
        rc, out, err = run(["gh", *args], repo_root)
        if rc != 0:
            raise RuntimeError(err.strip() or f"gh exited {rc}")
        return out

    for number in numbers:
        try:
            cancel_active_runs(gh, target_repo, number)
        except (RuntimeError, ValueError, OSError):
            continue


def _open_sailed_pr_numbers(repo_root: Path, run: CommandRunner, *, repo: str | None = None) -> list[int]:
    target_repo = repo if repo is not None else _resolve_github_repo(repo_root, run)
    if not target_repo:
        return []
    rc, out, _ = run(["gh", "pr", "list", "--repo", target_repo, "--state", "open", "--limit", "100", "--json", "number,labels"], repo_root)
    if rc != 0:
        return []
    try:
        prs = json.loads(out) if out.strip() else []
    except json.JSONDecodeError:
        return []
    return [int(pr["number"]) for pr in prs if isinstance(pr, dict) and isinstance(pr.get("number"), int)
            and any(isinstance(label, dict) and label.get("name") == LABEL_SAILED for label in pr.get("labels", []))]


def _cancel_open_sailed_runs(repo_root: Path, run: CommandRunner) -> None:
    repo = _resolve_github_repo(repo_root, run)
    if not repo:
        return
    _cancel_sailed_runs(_open_sailed_pr_numbers(repo_root, run, repo=repo), repo_root, run, repo=repo)


def _comment_login(comment: Mapping[str, Any]) -> str:
    author = comment.get("author") or comment.get("user")
    return str(author.get("login") or "") if isinstance(author, Mapping) else ""

def _ocr_marker_state(comments: Sequence[Mapping[str, Any]]) -> tuple[bool, str | None]:
    present, head = False, None
    for comment in comments:
        body = str(comment.get("body") or "")
        if "ocr-review-state" not in body: continue
        present = True
        match = OCR_STATE_RE.search(body)
        head = match.group(1) if match else None
    return present, head

def _comment_review_blockers(pr: Mapping[str, Any], *, head_sha: str, ocr_waived: bool = False) -> tuple[bool, bool, str | None]:
    raw_comments = pr.get("comments")
    if not isinstance(raw_comments, list) or not head_sha: return False, False, None
    comments = [c for c in raw_comments if isinstance(c, Mapping)]
    marker_present, ocr_reviewed_head = _ocr_marker_state(comments)
    ocr_marker_ok = marker_present and bool(ocr_reviewed_head)
    repair_heads = {head_sha, ocr_reviewed_head} - {None, ""}
    ocr_findings_count, has_repair_summary, has_repair_hold = 0, False, False
    for comment in comments:
        body, login = str(comment.get("body") or ""), _comment_login(comment)
        if "<!-- ocr-summary -->" in body:
            found_match = OCR_FOUND_RE.search(body)
            badges = [ocr_findings.parse_badge(match.group(0)) for match in ocr_findings.BADGE_RE.finditer(body)]
            actionable = [item for item in badges if item[1] in OCR_ACTIONABLE_SEVERITIES or item[0] == "security"]
            ocr_findings_count = int(found_match.group(1)) if found_match and (not badges or actionable) else 0
        if login in TRUSTED_BOT_LOGINS and "# [agent-pr-repair]" in body and any(f"(head {head})" in body for head in repair_heads):
            has_repair_summary = True
            if any(any(head.startswith(hm.group(1)) or hm.group(1).startswith(head) for head in repair_heads) for hm in REPAIR_HOLD_RE.finditer(body)):
                has_repair_hold = True
    loop_records = list(review_loop_state.records(comments))
    latest_record = loop_records[-1] if loop_records else None
    if latest_record is not None and not latest_record.reviewed_head: return ocr_marker_ok, False, "review loop reviewed head unknown"
    states = [record.repair_state for record in loop_records if record.repair_state is not None]
    latest_repair_state = states[-1] if states else None
    review_loop_ok = latest_repair_state == "success"
    if latest_repair_state is not None and not review_loop_ok: return ocr_marker_ok, False, f"repair not settled ({latest_repair_state})"
    if has_repair_hold: return ocr_marker_ok, review_loop_ok, "repair report hold"
    if ocr_marker_ok and not ocr_waived and ocr_findings_count > 0 and not has_repair_summary:
        return ocr_marker_ok, review_loop_ok, f"ocr findings awaiting repair ({ocr_findings_count})"
    return ocr_marker_ok, review_loop_ok, None

def _labels_of(pr: Mapping[str, Any]) -> set[str]:
    return {str(i.get("name")) for i in (pr.get("labels") or []) if isinstance(i, dict) and isinstance(i.get("name"), str)}

def _pr_metadata_blockers(pr: Mapping[str, Any], *, tracked_branches: set[str]) -> str | None:
    if pr.get("isDraft"): return "draft"
    branch = _normalize_branch(str(pr.get("headRefName") or ""))
    if not branch or branch.startswith("batch/"): return "batch branch"
    if branch in tracked_branches: return "already tracked in dock or active batch"
    labels = _labels_of(pr)
    if labels & {LABEL_BATCH, LABEL_QUEUED, LABEL_SAILED, LABEL_SOLO}: return "already batch-labeled"
    if labels & HOLD_LABELS: return "hold label"
    body = str(pr.get("body") or "")
    if "<!-- no-auto-merge -->" in body or "do not merge" in body.casefold(): return "opt-out in body"
    return "merge conflict" if str(pr.get("mergeable") or "").upper() == "CONFLICTING" else None

def _latest_rollup_by_name(rollup: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    latest: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for item in rollup:
        name, stamp = str(item.get("name") or item.get("context") or ""), str(item.get("completedAt") or "")
        prior_stamp, _ = latest.get(name, ("", item))
        if name not in latest or (stamp and (not prior_stamp or stamp > prior_stamp)): latest[name] = (stamp, item)
    return [item for _, item in latest.values()]

def _sha_matches(pinned: str, head: str) -> bool:
    return bool(pinned and head) and (pinned.startswith(head) or head.startswith(pinned))

def _reviewed_revision_blocker(pr: Mapping[str, Any], *, revision: str, receipt: ReviewedRevision | None = None) -> str | None:
    head_sha = str(pr.get("headRefOid") or "")
    if not head_sha: return "reviewed revision unknown"
    if not _sha_matches(head_sha, revision): return f"member revision changed after review (pinned {revision[:10]}, PR head {head_sha[:10]})"
    if len(head_sha) != 40: return "reviewed revision unknown"
    if receipt is not None:
        if not receipt.review_head: return "review receipt head missing"
        if receipt.sha != head_sha or receipt.review_head != head_sha:
            return f"review receipt head mismatch (recorded {receipt.review_head[:10] or 'unknown'}, head {head_sha[:10]})"
    if str(pr.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED": return "changes requested"
    labels = _labels_of(pr)
    if labels & HOLD_LABELS: return "hold label"
    comments = [c for c in (pr.get("comments") or []) if isinstance(c, Mapping)] if isinstance(pr.get("comments"), list) else []
    ocr_waived = bool({"ocr-waived", "approved-ocr-waiver"} & labels)
    marker_present, ocr_marker_head = _ocr_marker_state(comments)
    if marker_present and not ocr_waived and not ocr_marker_head: return "ocr review head unknown"
    rollup = _latest_rollup_by_name([item for item in (pr.get("statusCheckRollup") or []) if isinstance(item, dict)])
    if not rollup: return "no checks reported"
    ocr_marker_ok, review_loop_ok, comment_blocker = _comment_review_blockers(pr, head_sha=head_sha, ocr_waived=ocr_waived)
    has_ocr, has_review = ocr_waived or ocr_marker_ok, review_loop_ok
    for item in rollup:
        name = str(item.get("name") or item.get("context") or "")
        if name in ADVISORY_CHECKS: continue
        low, workflow = name.casefold(), str(item.get("workflowName") or "").casefold()
        if ocr_waived and (("ocr" in workflow and low == "review") or (not workflow and "ocr" in low)): continue
        status, conclusion, state = str(item.get("status") or "").upper(), str(item.get("conclusion") or "").upper(), str(item.get("state") or "").upper()
        if status and status != "COMPLETED" and not conclusion: return f"check pending: {name}"
        if conclusion and conclusion not in PASSING_CONCLUSIONS: return f"check failed: {name} ({conclusion})"
        if state in {"PENDING", "EXPECTED"}: return f"status pending: {name}"
        if state in {"FAILURE", "ERROR"}: return f"status failed: {name} ({state})"
        if conclusion != "SUCCESS" and state != "SUCCESS": continue
        if ("ocr" in workflow and low == "review") or (not workflow and "ocr" in low): has_ocr = True
        if ("review loop" in workflow and low in {"repair", "update_state", "review"}) or (not workflow and "review" in low and "ocr" not in low): has_review = True
    if not has_ocr: return "ocr-review not passed"
    if comment_blocker is not None: return comment_blocker
    return None if has_review else "review-loop not passed"

def _pr_admission_blockers(pr: Mapping[str, Any], *, tracked_branches: set[str]) -> str | None:
    if (meta_blocker := _pr_metadata_blockers(pr, tracked_branches=tracked_branches)) is not None: return meta_blocker
    return _reviewed_revision_blocker(pr, revision=str(pr.get("headRefOid") or ""))

def admit_eligible_prs(state: BatchState, *, repo_root: Path, now: datetime | None = None, dry_run: bool = False, run: CommandRunner = _default_run) -> dict[str, Any]:
    rc, out, err = run(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,headRefName,baseRefName,headRefOid,reviewDecision,title,isDraft,labels,body,mergeable"], repo_root)
    if rc != 0: raise RuntimeError(f"gh pr list failed during batch admission: {err.strip()}")
    try: prs = json.loads(out) if out.strip() else []
    except json.JSONDecodeError as exc: raise RuntimeError(f"invalid gh pr list output: {exc}") from exc
    tracked = {_normalize_branch(e.branch) for e in state.dock} | ({_normalize_branch(e.branch) for e in state.active_batch.members} if state.active_batch is not None else set())
    repo = _resolve_github_repo(repo_root, run)
    if not repo: raise RuntimeError("refusing batch admission: repository identity unknown")
    admitted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    listed = sorted((pr for pr in prs if isinstance(pr, dict)), key=lambda pr: str(pr.get("baseRefName") or state.base) != state.base) if isinstance(prs, list) else []
    for pr in listed:
        number, branch, base = pr.get("number"), _normalize_branch(str(pr.get("headRefName") or "")), _normalize_branch(str(pr.get("baseRefName") or state.base))
        blocker = _pr_metadata_blockers(pr, tracked_branches=tracked)
        if blocker is None and base != state.base and base not in tracked: blocker = f"base {base} is not docked or sailed in this batch"
        if blocker is None:
            candidate: Mapping[str, Any] = pr
            if "statusCheckRollup" not in pr and isinstance(number, int):
                v_rc, v_doc, v_err = _gh_json(["gh", "pr", "view", str(number), "--json", "statusCheckRollup,comments"], repo_root, run, {})
                if v_rc != 0: blocker = f"pr detail lookup failed: {v_err.strip()[:120]}"
                else:
                    enriched = dict(pr)
                    if isinstance(v_doc, dict): enriched["statusCheckRollup"], enriched["comments"] = v_doc.get("statusCheckRollup") or [], v_doc.get("comments") or []
                    candidate = enriched
            if blocker is None: blocker = _pr_admission_blockers(candidate, tracked_branches=tracked)
        if blocker is not None: skipped.append({"pr": number, "branch": branch, "reason": blocker}); continue
        if dry_run: admitted.append({"pr": number, "branch": branch, "sha": str(pr.get("headRefOid") or ""), "dry_run": True}); tracked.add(branch); continue
        fetch_rc, _, fetch_err = run(["git", "-C", str(repo_root), "fetch", "origin", branch], None)
        if fetch_rc != 0: skipped.append({"pr": number, "branch": branch, "reason": f"git fetch failed: {fetch_err.strip()[:120]}"}); continue
        tip_rc, tip_out, _ = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"origin/{branch}^{{commit}}"], None)
        pr_head = str(pr.get("headRefOid") or "")
        if tip_rc != 0 or not tip_out.strip() or not _sha_matches(tip_out.strip(), pr_head):
            skipped.append({"pr": number, "branch": branch, "reason": "branch head changed before admission"}); continue
        entry = enqueue_branch(state, repo_root=repo_root, branch=f"origin/{branch}", title=str(pr.get("title") or branch), now=now, run=run)
        entry.reviewed = ReviewedRevision(number=int(number), base=base, sha=entry.sha, repo=repo, review_head=entry.sha) if isinstance(number, int) else None
        label_err = _label_pr(int(number), LABEL_QUEUED, True, repo_root, run) if isinstance(number, int) else ""
        admitted.append({"pr": number, "branch": entry.branch, "sha": entry.sha, "label_error": label_err})
        tracked.add(entry.branch)
    return {"admitted": admitted, "skipped": skipped, "dock_count": len(state.dock)}

def cited_domain_rules(texts: Sequence[str]) -> list[str]: return sorted({r for t in texts for r in DOMAIN_RULE_ID.findall(t)})
def closing_issues(texts: Sequence[str]) -> list[int]: return sorted({int(n) for t in texts for n in CLOSING_KEYWORD.findall(t)})

def guardrail_evidence_lines(texts: Sequence[str]) -> list[str]:
    found: dict[str, None] = {}
    for text in texts:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"): continue
            if line.startswith(("- ", "* ")): line = line[2:].strip()
            if not line or line.startswith("#"): continue
            lowered = line.casefold()
            if any(bp in lowered for bp in GUARDRAIL_BOILERPLATE_SUBSTRINGS): continue
            if pr_body_lint.PLACEHOLDER.search(line) or pr_body_lint.BARE_PLACEHOLDER.search(line): continue
            if any(tok in lowered for tok in GUARDRAIL_EVIDENCE_TOKENS): found[line] = None
    return list(found)

def _append_decisions_bullets(body: str, items: Sequence[str]) -> str:
    bullets, lines = [f"- {item}" for item in items], body.splitlines()
    try: start = next(i for i, ln in enumerate(lines) if ln.strip().casefold() == "## decisions")
    except StopIteration: return "\n".join([*lines, "", "## Decisions", "", *bullets])
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip(): insert_at -= 1
    return "\n".join([*lines[:insert_at], *bullets, *lines[insert_at:]])

def extend_batch_pr_closes(pr_number: int | None, texts: Sequence[str], repo_root: Path, run: CommandRunner) -> str:
    if pr_number is None: return ""
    rc, body, err = run(["gh", "pr", "view", str(pr_number), "--json", "body", "--jq", ".body"], repo_root)
    if rc != 0: return f"gh pr view {pr_number} failed: {err.strip()[:200]}"
    missing_closes = sorted(set(closing_issues(texts)) - set(closing_issues([body])))
    existing_evidence = set(guardrail_evidence_lines([body]))
    missing_evidence = [ln for ln in guardrail_evidence_lines(texts) if ln not in existing_evidence]
    if not missing_closes and not missing_evidence: return ""
    updated = body.rstrip("\n")
    if missing_evidence: updated = _append_decisions_bullets(updated, missing_evidence)
    if missing_closes:
        lines = [f"Closes #{n}" for n in missing_closes]
        updated = updated.replace(NO_CLOSING_REFS, "\n".join(lines)) if NO_CLOSING_REFS in updated else "\n".join([updated, *lines])
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="user-batch-body-", suffix=".md", delete=False) as tmp:
        tmp.write(updated + "\n")
        body_file = Path(tmp.name)
    try: rc, _, err = run(["gh", "pr", "edit", str(pr_number), "--body-file", str(body_file)], repo_root)
    finally: body_file.unlink(missing_ok=True)
    return "" if rc == 0 else f"gh pr edit {pr_number} --body-file failed: {err.strip()[:200]}"

def _member_texts(member: DockEntry, base: str, worktree_dir: Path, repo_root: Path, run: CommandRunner) -> tuple[int | None, list[str]]:
    texts: list[str] = []
    rc, log, _ = run(["git", "-C", str(worktree_dir), "log", "--format=%B", f"origin/{base}..{member.sha}"], None)
    if rc == 0: texts.append(log)
    rc, prs, _ = _gh_json(["gh", "pr", "list", "--state", "all", "--head", member.branch.removeprefix("origin/"), "--json", "number,body,state"], repo_root, run, [])
    number: int | None = None
    if rc == 0 and isinstance(prs, list):
        candidates = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)]
        open_prs = [p for p in candidates if str(p.get("state") or "").upper() == "OPEN"]
        chosen = max(open_prs or candidates, key=lambda p: p["number"], default=None)
        if chosen is not None:
            number = int(chosen["number"])
            texts.append(str(chosen.get("body") or ""))
    return number, texts

def merge_subject(branch: str, sha: str, verb: str = "merge") -> str:
    suffix, head = f" ({sha[:10]})", f"chore(batch): {verb} "
    return head + branch[: MAX_SUBJECT - len(head) - len(suffix)] + suffix

def render_batch_pr_body(batch_branch: str, members: Sequence[DockEntry], base: str, paths: Sequence[str], issues: Sequence[int] = (), member_prs: Mapping[str, int] | None = None, domain_rules: Sequence[str] = (), guardrail_evidence: Sequence[str] = ()) -> str:
    prs = member_prs or {}
    member_lines = "\n".join(f"- `{m.branch}` (`{m.sha[:10]}`): {m.title}" + (f" (#{prs[m.branch]})" if m.branch in prs else "") for m in members)
    refs = [f"Closes #{number}" for number in issues] or [NO_CLOSING_REFS]
    body = "\n".join([
        "## What changed", "", f"Batched {len(members)} Stage-1-reviewed branch(es) into `{batch_branch}` targeting `{base}`:", "", member_lines, "",
        "## Why", "", "Amortize heavy CI validation across multiple reviewed branches in a single user-level batch PR (Rule B).", "",
        "## Decisions", "", "- Keep member branches immutable and resolve any batch CI failure by merging a fix-forward branch into this batch PR.",
        *([f"- Domain rules cited by the member branches: {', '.join(domain_rules)}."] if domain_rules else []),
        *(f"- {line}" for line in guardrail_evidence), "",
        "## Affected behaviour", "", "Combines the scoped changes of the listed member branches; no behaviour changes beyond those branches.", "",
        "## Verification", "", "- `gh-batch-merge batch status` confirmed all member branches were docked after fast tier-0 and per-branch review.",
        f"- Heavy focused validation runs once on `{batch_branch}`.", "",
        "## Not verified / risks", "", "- Cross-branch interaction between member branches is verified by this batch PR's heavy CI run; rollback is a single revert or fix-forward merge.", "",
        "## Refs", "", *refs, "",
    ])
    if problems := pr_body_lint.lint(body, paths): raise RuntimeError(f"generated batch PR body failed pr_body_lint: {problems}")
    return body

def _verify_member_revision(branch: str, pinned: str, base: str, repo_root: Path, run: CommandRunner, *, allow_move: bool = True, approved_bases: Sequence[str] = (), expected: ReviewedRevision | None = None) -> tuple[ReviewedRevision | None, str]:
    branch = _normalize_branch(branch)
    rc, _, err = run(["git", "-C", str(repo_root), "fetch", "origin", branch], None)
    if rc != 0: return None, f"git fetch origin {branch} failed: {err.strip()[:120]}"
    rc, out, _ = run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"origin/{branch}^{{commit}}"], None)
    tip = out.strip()
    if rc != 0 or not tip: return None, "remote tip unknown"
    rc, payload, err = _gh_json(["gh", "pr", "list", "--state", "open", "--head", branch, "--limit", "2", "--json", "number,state,isDraft,baseRefName,reviewDecision,headRefOid,labels,statusCheckRollup,comments"], repo_root, run, None)
    if rc != 0 or not isinstance(payload, list): return None, f"review evidence lookup failed: {err.strip()[:120]}"
    prs = [item for item in payload if isinstance(item, dict)]
    if not prs: return None, "no open PR evidence"
    if len(prs) > 1: return None, f"{len(prs)} open PRs share head {branch}; identity ambiguous"
    pr = prs[0]
    if not isinstance(pr.get("number"), int): return None, "PR number unknown"
    pr_base = _normalize_branch(str(pr.get("baseRefName") or ""))
    allowed_bases = {_normalize_branch(base), *(_normalize_branch(b) for b in approved_bases)}
    repo = _resolve_github_repo(repo_root, run)
    if not repo: return None, "PR repository unknown"
    if expected is not None:
        if repo_blocker := _repo_identity_blocker(expected, repo): return None, repo_blocker
        if expected.number != pr["number"]: return None, f"PR identity changed (recorded #{expected.number}, found #{pr['number']})"
        if expected.base: allowed_bases.add(_normalize_branch(expected.base))
    if pr_base not in allowed_bases: return None, f"PR #{pr['number']} targets {pr.get('baseRefName')}, not {base}"
    if expected is not None and pr_base != expected.base: return None, f"PR #{pr['number']} targets {pr_base or 'unknown'}, recorded base was {expected.base}"
    if str(pr.get("state") or "").upper() != "OPEN" or pr.get("isDraft"): return None, "PR is not an open ready PR"
    if _labels_of(pr) & HOLD_LABELS: return None, "hold label present"
    if str(pr.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED": return None, "changes requested"
    head = str(pr.get("headRefOid") or "")
    if not _sha_matches(head, tip): return None, f"PR head differs from origin tip {tip[:10]}"
    reviewed = pinned if _sha_matches(pinned, tip) else tip
    if reviewed != pinned and not allow_move: return None, f"revision changed after review (pinned {pinned[:10]}, origin tip {tip[:10]})"
    receipt = expected if expected is not None and head == expected.sha else None
    if blocker := _reviewed_revision_blocker(pr, revision=reviewed, receipt=receipt):
        return None, blocker if reviewed == pinned else f"moved from reviewed {pinned[:10]} to {tip[:10]} without review evidence: {blocker}"
    if len(head) != 40: return None, "reviewed revision unknown"
    return ReviewedRevision(number=pr["number"], base=pr_base, sha=head, repo=repo, review_head=head), ""

def _push_failure_detail(push_out: str, push_err: str) -> str:
    combined = (push_out + push_err).strip()
    lines, keep = combined.splitlines(), []
    for index, line in enumerate(lines):
        if PUSH_FAILURE_LINE.search(line):
            if line.strip().startswith("FAILED") and index > 0: keep.append(lines[index - 1])
            keep.append(line)
            if index + 1 < len(lines): keep.append(lines[index + 1])
    return (chr(10).join(keep) if keep else combined)[-PUSH_DETAIL_LIMIT:]

def _push_with_marker(run: CommandRunner, cmd: Sequence[str]) -> tuple[int, str, str]:
    os.environ[BATCH_PUSH_MARKER] = "1"
    try: return run(cmd, None)
    finally: os.environ.pop(BATCH_PUSH_MARKER, None)

def _accept_formal_drift(worktree_dir: Path, push_output: str, run: CommandRunner, *, config: Config | None = None) -> list[str]:
    cmd_template = config.formal_accept_cmd if config is not None else FORMAL_ACCEPT_COMMAND
    if not cmd_template:
        return []
    skills = list(dict.fromkeys(m.group(1) for m in FORMAL_DRIFT_LINE.finditer(push_output)))
    return [
        s
        for s in skills
        if run([part.replace("{skill}", s) for part in cmd_template], worktree_dir)[0] == 0
    ]

def _push_candidate(worktree_dir: Path, batch_branch: str, run: CommandRunner) -> None:
    push_cmd = ["git", "-C", str(worktree_dir), "push", "origin", f"HEAD:refs/heads/{batch_branch}"]
    rc, push_out, push_err = _push_with_marker(run, push_cmd)
    if rc == 0: return
    if _accept_formal_drift(worktree_dir, (push_out + push_err).strip(), run):
        rc, push_out, push_err = _push_with_marker(run, push_cmd)
    if rc != 0: raise RuntimeError(f"git push origin {batch_branch} failed:\n{_push_failure_detail(push_out, push_err)}")

def _native_git() -> str:
    return "/usr/bin/git" if Path("/usr/bin/git").is_file() else "git"

@contextlib.contextmanager
def _batch_worktree(repo_root: Path, base_ref: str, prefix: str, run: CommandRunner) -> Iterator[Path]:
    rc, _, err = run(["git", "-C", str(repo_root), "fetch", "origin", base_ref], None)
    if rc != 0: raise RuntimeError(f"git fetch origin {base_ref} failed: {err.strip()}")
    worktree_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        rc, _, err = run([_native_git(), "-C", str(repo_root), "worktree", "add", "--detach", str(worktree_dir), f"origin/{base_ref}"], None)
        if rc != 0: raise RuntimeError(f"git worktree add failed: {err.strip()}")
        _prepare_worktree_runtime(worktree_dir, run)
        yield worktree_dir
    finally:
        run([_native_git(), "-C", str(repo_root), "worktree", "remove", "--force", str(worktree_dir)], None)
        shutil.rmtree(worktree_dir, ignore_errors=True)

def _check_merge_integrity(worktree_dir: Path, before_ref: str, batch_branch: str, run: CommandRunner) -> None:
    rc, out, err = run([sys.executable, str(Path(__file__).with_name("merge_integrity.py")), "--repo", str(worktree_dir), "--before", f"origin/{before_ref}"], None)
    if rc != 0: raise RuntimeError(f"merge_integrity failed on {batch_branch}: {(err or out).strip()}")

def _dependency_order(members: Sequence[DockEntry], bases: Mapping[str, str]) -> list[DockEntry]:
    pending, ordered = list(members), []
    while pending:
        names = {_normalize_branch(m.branch) for m in pending}
        def blocked(member: DockEntry) -> bool:
            member_base = _normalize_branch(bases.get(_normalize_branch(member.branch), ""))
            return member_base != _normalize_branch(member.branch) and member_base in names
        ready = [m for m in pending if not blocked(m)]
        if not ready:
            return [*ordered, *pending]
        ready_names = {_normalize_branch(m.branch) for m in ready}
        ordered.extend(ready)
        pending = [m for m in pending if _normalize_branch(m.branch) not in ready_names]
    return ordered

def _merge_members(worktree_dir: Path, members: Sequence[DockEntry], verb: str, base: str, repo_root: Path, run: CommandRunner, *, approved_bases: Sequence[str] = ()) -> tuple[list[DockEntry], list[dict[str, str]], list[DockEntry], dict[str, ReviewedRevision], list[dict[str, str]]]:
    included, conflicts, landed, reconcile_errors = [], [], [], []
    reviewed: dict[str, ReviewedRevision] = {}
    bases: dict[str, str] = {}
    to_merge: list[DockEntry] = []
    for member in members:
        tip = _remote_tip(member.branch, repo_root, run)
        if _landed_contents(tip, base, repo_root, run):
            outcome = _reconcile_landed_member(member, tip, base, repo_root, run)
            if outcome.confirmed:
                landed.append(member)
            else:
                reconcile_errors.append({"branch": member.branch, "status": outcome.status, "error": outcome.error})
                print(f"landed member {member.branch} kept docked: {outcome.status}: {outcome.error}", file=sys.stderr, flush=True)
            continue
        current, blocker = _verify_member_revision(member.branch, member.sha, base, repo_root, run, approved_bases=approved_bases, expected=member.reviewed)
        if blocker and run(["git", "-C", str(worktree_dir), "merge-base", "--is-ancestor", member.sha, "HEAD"], None)[0] != 0:
            raise RuntimeError(f"refusing {'join' if verb == 'join' else 'sail'}: member {member.branch} {blocker}")
        if current is not None:
            reviewed[_normalize_branch(member.branch)] = current
            member.sha = current.sha
            member.reviewed = current
            bases[_normalize_branch(member.branch)] = current.base
        else:
            bases[_normalize_branch(member.branch)] = member.reviewed.base if member.reviewed is not None else ""
        to_merge.append(member)
    for member in _dependency_order(to_merge, bases):
        rc, m_out, m_err = run(["git", "-C", str(worktree_dir), "merge", "--no-ff", "--no-edit", "-m", merge_subject(member.branch, member.sha, verb=verb), member.sha], None)
        if rc == 0:
            if "Already up to date" in (m_out + m_err):
                outcome = _reconcile_landed_member(member, _remote_tip(member.branch, repo_root, run) or member.sha, base, repo_root, run)
                if outcome.confirmed:
                    landed.append(member)
                else:
                    reconcile_errors.append({"branch": member.branch, "status": outcome.status, "error": outcome.error})
                    print(f"landed member {member.branch} kept docked: {outcome.status}: {outcome.error}", file=sys.stderr, flush=True)
            else:
                included.append(member)
        else:
            run(["git", "-C", str(worktree_dir), "merge", "--abort"], None)
            conflicts.append({"branch": member.branch, "error": (m_err or m_out).strip()[:300]})
    return included, conflicts, landed, reviewed, reconcile_errors

def sail_batch(state: BatchState, *, repo_root: Path, force: bool = False, dry_run: bool = False, now: datetime | None = None, run: CommandRunner = _default_run) -> dict[str, Any]:
    pr_state = refresh_active_batch(state, repo_root=repo_root, run=run)
    decision = evaluate_rule_b(state, now=now, force=force)
    if not decision.should_sail: return {"sailed": False, "active_pr_state": pr_state, "decision": asdict(decision)}
    if decision.join_active:
        join_result = _join_active_batch(state, repo_root=repo_root, dry_run=dry_run, now=now, run=run)
        join_result.setdefault("decision", asdict(decision))
        return join_result
    batch_branch = f"batch/{_sanitize_slug(state.user)}-{(now or _utc_now()).strftime('%Y%m%d-%H%M%S')}"
    if dry_run: return {"sailed": False, "dry_run": True, "planned_branch": batch_branch, "planned_members": [asdict(m) for m in state.dock], "decision": asdict(decision)}
    with _batch_worktree(repo_root, state.base, "user-batch-wt-", run) as worktree_dir:
        included, conflicts, landed, reviewed, reconcile_errors = _merge_members(worktree_dir, state.dock, "merge", state.base, repo_root, run, approved_bases=[m.branch for m in state.dock])
        if conflicts:
            detail = "; ".join(f"{item['branch']}: {item['error']}" for item in conflicts)
            raise RuntimeError(f"refusing partial sail: docked branches conflict with origin/{state.base}: {detail}")
        if not included:
            if landed:
                landed_names = {_normalize_branch(m.branch) for m in landed}
                state.dock = [m for m in state.dock if _normalize_branch(m.branch) not in landed_names]
                return {"sailed": False, "reconciled": [asdict(m) for m in landed], "reconcile_errors": reconcile_errors, "reason": f"all docked branches already landed on origin/{state.base}", "decision": asdict(decision), "remaining_dock": len(state.dock)}
            if reconcile_errors:
                detail = "; ".join(f"{item['branch']}: {item['error']}" for item in reconcile_errors)
                raise RuntimeError(f"refusing sail: landed member reconciliation unconfirmed: {detail}")
            raise RuntimeError(f"no docked branches merged cleanly into origin/{state.base}: {conflicts}")
        rc, changed, diff_err = run(["git", "-C", str(worktree_dir), "diff", "--name-only", f"origin/{state.base}", "HEAD"], None)
        if rc != 0: raise RuntimeError(f"git diff against origin/{state.base} failed: {diff_err.strip()}")
        if not changed.strip(): raise RuntimeError(f"refusing to sail: batch has no independent diff against origin/{state.base}")
        member_prs = {m.branch: reviewed[_normalize_branch(m.branch)].number for m in included if _normalize_branch(m.branch) in reviewed}
        texts = []
        for member in included:
            texts.extend(_member_texts(member, state.base, worktree_dir, repo_root, run)[1])
        _check_merge_integrity(worktree_dir, state.base, batch_branch, run)
        _push_candidate(worktree_dir, batch_branch, run)
    pr_number, pr_url, label_error = _open_batch_pr(state, batch_branch, included, member_prs, reviewed, changed.split(), closing_issues(texts), cited_domain_rules(texts), guardrail_evidence_lines(texts), repo_root=repo_root, now=now, run=run)
    included_names = {_normalize_branch(m.branch) for m in included + landed}
    state.dock = [m for m in state.dock if _normalize_branch(m.branch) not in included_names]
    state.active_batch = ActiveBatch(branch=batch_branch, pr_number=pr_number, pr_url=pr_url, opened_at=_iso_now(now), members=included)
    return {"sailed": True, "batch_branch": batch_branch, "pr_number": pr_number, "pr_url": pr_url, "label_error": label_error, "included": [asdict(m) for m in included], "reconciled": [asdict(m) for m in landed], "reconcile_errors": reconcile_errors, "conflicts": conflicts, "remaining_dock": len(state.dock)}

def _join_active_batch(state: BatchState, *, repo_root: Path, dry_run: bool = False, now: datetime | None = None, run: CommandRunner = _default_run) -> dict[str, Any]:
    active = state.active_batch
    if active is None: raise RuntimeError("join requested without an active batch")
    batch_branch = active.branch
    if dry_run: return {"sailed": False, "joined": False, "dry_run": True, "planned_branch": batch_branch, "planned_members": [asdict(m) for m in state.dock]}
    with _batch_worktree(repo_root, batch_branch, "user-batch-join-", run) as worktree_dir:
        included, conflicts, landed, reviewed, reconcile_errors = _merge_members(worktree_dir, state.dock, "join", state.base, repo_root, run, approved_bases=[m.branch for m in (*state.dock, *state.active_batch.members, *state.active_batch.fix_forwards)])
        if conflicts:
            detail = "; ".join(f"{item['branch']}: {item['error']}" for item in conflicts)
            raise RuntimeError(f"refusing partial join: docked branches conflict with origin/{batch_branch}: {detail}")
        if not included:
            if landed:
                landed_names = {_normalize_branch(m.branch) for m in landed}
                state.dock = [m for m in state.dock if _normalize_branch(m.branch) not in landed_names]
                return {"sailed": False, "joined": False, "reconciled": [asdict(m) for m in landed], "reconcile_errors": reconcile_errors, "reason": f"all docked branches already landed on origin/{batch_branch}", "remaining_dock": len(state.dock)}
            if reconcile_errors:
                detail = "; ".join(f"{item['branch']}: {item['error']}" for item in reconcile_errors)
                raise RuntimeError(f"refusing join: landed member reconciliation unconfirmed: {detail}")
            raise RuntimeError(f"no docked branches merged cleanly into origin/{batch_branch}: {conflicts}")
        texts = [t for m in included for t in _member_texts(m, state.base, worktree_dir, repo_root, run)[1]]
        _check_merge_integrity(worktree_dir, batch_branch, batch_branch, run)
        _push_candidate(worktree_dir, batch_branch, run)
    included_names = {_normalize_branch(m.branch) for m in included + landed}
    state.dock = [m for m in state.dock if _normalize_branch(m.branch) not in included_names]
    active.members.extend(included)
    active.last_join_at = _iso_now(now)
    closes_error = extend_batch_pr_closes(active.pr_number, texts, repo_root, run)
    _, sync_errors = _sync_member_labels(included, reviewed, state.base, repo_root, run, approved_bases=[m.branch for m in (*included, *active.members)])
    return {"sailed": True, "joined": True, "batch_branch": batch_branch, "pr_number": active.pr_number, "pr_url": active.pr_url, "included": [asdict(m) for m in included], "reconciled": [asdict(m) for m in landed], "reconcile_errors": reconcile_errors, "conflicts": conflicts, "closes_error": closes_error, "label_errors": sync_errors, "remaining_dock": len(state.dock)}

def _open_batch_pr(state: BatchState, batch_branch: str, included: list[DockEntry], member_prs: dict[str, int], reviewed: Mapping[str, ReviewedRevision], changed: list[str], closing: list[int], domain_rules: list[str], guardrail_evidence: Sequence[str] = (), *, repo_root: Path, now: datetime | None, run: CommandRunner) -> tuple[int | None, str, str]:
    title = f"batch({state.user}): {len(included)} branch(es) ({', '.join(m.branch for m in included[:3])})" + (f" +{len(included) - 3} more" if len(included) > 3 else "")
    body = render_batch_pr_body(batch_branch, included, state.base, changed, closing, member_prs, domain_rules, guardrail_evidence)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="user-batch-body-", suffix=".md", delete=False) as tmp:
        tmp.write(body)
        body_file = Path(tmp.name)
    try:
        rc, pr_out, pr_err = run(["gh", "pr", "create", "--base", state.base, "--head", batch_branch, "--title", title[:240], "--body-file", str(body_file)], repo_root)
        if rc != 0:
            _push_with_marker(run, ["git", "-C", str(repo_root), "push", "origin", "--delete", batch_branch])
            raise RuntimeError(f"gh pr create failed: {pr_err.strip()}")
        pr_url = pr_out.strip().splitlines()[-1].strip() if pr_out.strip() else ""
        match = re.search(r"/pull/(\d+)$", pr_url)
        pr_number = int(match.group(1)) if match else None
    finally: body_file.unlink(missing_ok=True)
    label_error = _label_pr(pr_number, LABEL_BATCH, True, repo_root, run) if pr_number else ""
    sailed_prs, sync_errors = _sync_member_labels(included, reviewed, state.base, repo_root, run, approved_bases=[m.branch for m in included])
    label_error = "; ".join(filter(None, [label_error, *sync_errors]))
    _cancel_sailed_runs(sailed_prs, repo_root, run)
    return pr_number, pr_url, label_error

def adopt_orphaned_batch_branch(
    state: BatchState,
    *,
    repo_root: Path,
    now: datetime | None = None,
    run: CommandRunner = _default_run,
) -> dict[str, Any] | None:
    if state.active_batch is not None or not state.dock:
        return None
    rc, out, err = run(
        ["git", "-C", str(repo_root), "ls-remote", "--heads", "origin", f"refs/heads/batch/{_sanitize_slug(state.user)}-*"],
        None,
    )
    if rc != 0:
        raise RuntimeError(f"git ls-remote for batch branches failed: {err.strip()}")
    refs = [line.split()[1] for line in out.splitlines() if line.strip()]
    for ref in refs:
        branch = ref.removeprefix("refs/heads/")
        rc, fetch_out, fetch_err = run(["git", "-C", str(repo_root), "fetch", "origin", branch], None)
        if rc != 0:
            raise RuntimeError(f"git fetch origin {branch} failed: {fetch_err.strip()}")
        rc, log_out, _ = run(["git", "-C", str(repo_root), "log", "--format=%s", f"origin/{state.base}..origin/{branch}"], None)
        if rc != 0 or not log_out.strip():
            continue
        rc, ts_out, _ = run(["git", "-C", str(repo_root), "log", "-1", "--format=%ct", f"origin/{branch}"], None)
        if rc != 0:
            continue
        head_ts = int(ts_out.strip() or 0)
        cutoff_ts = int(((now or _utc_now()) - timedelta(seconds=STALE_ADOPTION_MAX_AGE_S)).timestamp())
        if head_ts < cutoff_ts:
            print(f"Skipping stale orphan batch branch {branch}: head commit older than {STALE_ADOPTION_MAX_AGE_S // 3600}h", file=sys.stderr, flush=True)
            continue
        included: list[DockEntry] = []
        for subject in log_out.splitlines():
            match = re.fullmatch(r"chore\(batch\): merge (\S+) \(([0-9a-f]+)\)", subject)
            if not match:
                continue
            member_branch, member_sha = match.group(1), match.group(2)
            docked = next(
                (m for m in state.dock if _normalize_branch(m.branch) == _normalize_branch(member_branch) and m.sha.startswith(member_sha)),
                None,
            )
            if docked is not None:
                included.append(docked)
                continue
            rc, _, _ = run(["git", "-C", str(repo_root), "merge-base", "--is-ancestor", member_sha, f"origin/{state.base}"], None)
            if rc == 0:
                continue
            rc, title_out, _ = run(["git", "-C", str(repo_root), "log", "-1", "--format=%s", member_sha], None)
            included.append(
                DockEntry(branch=member_branch, sha=member_sha, title=title_out.strip() or member_branch, enqueued_at=_iso_now(now))
            )
        if not included:
            print(f"Skipping orphan batch branch {branch}: no member still needs landing on {state.base}", file=sys.stderr, flush=True)
            continue
        rc, pr_out, pr_err = run(
            ["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number,url,state", "--jq", ".[0]"],
            repo_root,
        )
        if rc != 0:
            raise RuntimeError(f"gh pr list --head {branch} failed: {pr_err.strip()}")
        existing = json.loads(pr_out) if pr_out.strip() else None
        if existing is not None and str(existing.get("state") or "").upper() != "OPEN":
            print(
                f"Skipping orphan batch branch {branch}: PR #{existing.get('number')} is already {str(existing.get('state')).lower()}",
                file=sys.stderr,
                flush=True,
            )
            continue
        reviewed: dict[str, ReviewedRevision] = {}
        blockers: list[str] = []
        for member in included:
            current, blocker = _verify_member_revision(member.branch, member.sha, state.base, repo_root, run, allow_move=False, approved_bases=[m.branch for m in included])
            if blocker or current is None:
                blockers.append(f"{member.branch}: {blocker or 'review evidence unavailable'}")
                continue
            reviewed[_normalize_branch(member.branch)] = current
            member.reviewed = current
        if blockers:
            print(f"Skipping orphan batch branch {branch}: member revision not verified: {'; '.join(blockers)}", file=sys.stderr, flush=True)
            continue
        if existing is not None:
            pr_number = existing.get("number")
            pr_url = existing.get("url", "")
            label_error = _label_pr(pr_number, LABEL_BATCH, True, repo_root, run) if pr_number else ""
        else:
            rc, changed_out, _ = run(["git", "-C", str(repo_root), "diff", "--name-only", f"origin/{state.base}", f"origin/{branch}"], None)
            if rc != 0:
                continue
            member_prs = {m.branch: reviewed[_normalize_branch(m.branch)].number for m in included}
            pr_number, pr_url, label_error = _open_batch_pr(
                state,
                branch,
                included,
                member_prs,
                reviewed,
                changed_out.split(),
                [],
                [],
                repo_root=repo_root,
                now=now,
                run=run,
            )
        adopted_names = {_normalize_branch(m.branch) for m in included}
        state.dock = [m for m in state.dock if _normalize_branch(m.branch) not in adopted_names]
        state.active_batch = ActiveBatch(
            branch=branch,
            pr_number=pr_number,
            pr_url=pr_url,
            opened_at=_iso_now(now),
            members=included,
        )
        return {
            "branch": branch,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "label_error": label_error,
            "members": [asdict(m) for m in included],
        }
    return None

def fix_forward(state: BatchState, *, repo_root: Path, branch: str | None = None, dry_run: bool = False, now: datetime | None = None, run: CommandRunner = _default_run) -> dict[str, Any]:
    refresh_active_batch(state, repo_root=repo_root, run=run)
    if state.active_batch is None: raise RuntimeError("no active batch PR to fix forward")
    resolved_branch, sha, title = _resolve_branch_info(repo_root, branch, run)
    batch_branch = state.active_batch.branch
    if dry_run: return {"dry_run": True, "batch_branch": batch_branch, "pr_number": state.active_batch.pr_number, "fix_branch": resolved_branch, "fix_sha": sha}
    approved_bases = [m.branch for m in (*state.active_batch.members, *state.active_batch.fix_forwards)]
    current, blocker = _verify_member_revision(resolved_branch, sha, state.base, repo_root, run, allow_move=False, approved_bases=approved_bases)
    if blocker or current is None: raise RuntimeError(f"refusing fix-forward of {resolved_branch} at {sha[:10]}: {blocker or 'review evidence unavailable'}")
    with _batch_worktree(repo_root, batch_branch, "user-batch-ff-", run) as worktree_dir:
        rc, _, merge_err = run(["git", "-C", str(worktree_dir), "merge", "--no-ff", "--no-edit", "-m", merge_subject(resolved_branch, sha, "fix-forward merge"), sha], None)
        if rc != 0:
            run(["git", "-C", str(worktree_dir), "merge", "--abort"], None)
            raise RuntimeError(f"fix-forward merge of {resolved_branch} conflicted: {merge_err.strip()}")
        ff_texts = _member_texts(DockEntry(branch=resolved_branch, sha=sha, title=title, enqueued_at=""), state.base, worktree_dir, repo_root, run)[1]
        _check_merge_integrity(worktree_dir, state.base, batch_branch, run)
        _push_candidate(worktree_dir, batch_branch, run)
    ff_entry = DockEntry(branch=resolved_branch, sha=sha, title=title, enqueued_at=_iso_now(now), reviewed=current)
    state.active_batch.fix_forwards.append(ff_entry)
    closes_error = extend_batch_pr_closes(state.active_batch.pr_number, ff_texts, repo_root, run)
    _, label_errors = _sync_member_labels([ff_entry], {_normalize_branch(resolved_branch): current}, state.base, repo_root, run, approved_bases=approved_bases)
    return {"closes_error": closes_error, "label_errors": label_errors, "fixed_forward": True, "batch_branch": batch_branch, "pr_number": state.active_batch.pr_number, "fix_branch": resolved_branch, "fix_sha": sha}

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="User-level PR batching (Rule B: 1 active batch PR, N branches or T min dock window).")
    for flag, kw in (("--repo-root", {"type": Path, "default": Path.cwd()}), ("--user", {"help": "Batch owner slug (default: current user)"}), ("--base", {"default": None}), ("--max-branches", {"type": int, "default": None}), ("--window-minutes", {"type": int, "default": None}), ("--state-file", {"type": Path, "default": None}), ("--json", {"action": "store_true"})):
        parser.add_argument(flag, **kw)
    sub = parser.add_subparsers(dest="action", required=True)
    p_enq = sub.add_parser("enqueue", help="Add current or named branch to the user batch dock")
    p_enq.add_argument("branch", nargs="?"); p_enq.add_argument("--title")
    sub.add_parser("status", help="Show active batch PR, dock queue, and Rule B readiness; reports label drift without editing labels")
    p_sail = sub.add_parser("sail", help="Open a batch PR if Rule B threshold or window is satisfied")
    p_sail.add_argument("--force", action="store_true"); p_sail.add_argument("--dry-run", action="store_true")
    p_ff = sub.add_parser("fix-forward", help="Merge a fix-forward branch into the active batch PR")
    p_ff.add_argument("branch", nargs="?"); p_ff.add_argument("--dry-run", action="store_true")
    sub.add_parser("drop", help="Remove a branch from the dock").add_argument("branch")
    sub.add_parser("admit", help="Deterministically enqueue all eligible green PRs into the dock").add_argument("--dry-run", action="store_true")
    p_tick = sub.add_parser("tick", help="Refresh active batch, admit eligible PRs, reconcile labels, and sail if Rule B is satisfied")
    p_tick.add_argument("--dry-run", action="store_true"); p_tick.add_argument("--no-admit", action="store_true")
    p_evict = sub.add_parser("evict", help="Evict a culprit branch from the active batch")
    p_evict.add_argument("branch"); p_evict.add_argument("--dry-run", action="store_true")
    return parser

def _print_text(action: str, state: BatchState, payload: dict[str, Any]) -> None:
    if action == "status":
        active = payload["active_batch"]
        print(f"Batch owner: {state.user} (Rule B: {state.max_branches} branches or {state.window_minutes}m window)")
        print(f"Active PR:   #{active['pr_number']} {active['branch']} ({active['pr_url']})" if active else "Active PR:   none")
        print(f"Dock ({len(state.dock)}):")
        for item in state.dock: print(f"  - {item.branch} ({item.sha[:10]}): {item.title}")
        print(f"Decision:    {'SAIL' if payload['decision']['should_sail'] else 'WAIT'} — {payload['decision']['reason']}")
        for drift in payload.get("label_drift", []):
            if drift: print(f"Label drift:   {drift}")
    elif action == "enqueue": print(f"Enqueued {payload['enqueued']['branch']} ({payload['enqueued']['sha'][:10]}). {payload['decision']['reason']}")
    elif action == "admit": print(f"Admitted {len(payload['admitted'])} PR(s); dock={payload['dock_count']}. {payload['decision']['reason']}")
    elif action in {"sail", "tick"}:
        if payload.get("adopted"): print(f"Adopted orphaned batch branch {payload['adopted']['branch']} -> PR #{payload['adopted']['pr_number']}")
        if payload.get("admitted"): print(f"Admitted {len(payload['admitted'])} PR(s) to dock")
        if payload.get("sailed"): print(f"Sailed {payload['batch_branch']} -> PR #{payload['pr_number']} ({payload['pr_url']}) with {len(payload['included'])} branch(es)")
        elif payload.get("dry_run"): print(f"[dry-run] Would sail {payload['planned_branch']} with {len(payload['planned_members'])} branch(es)")
        else: print(f"Not sailing: {payload['decision']['reason']}")
    elif action == "fix-forward": print(f"Fixed forward {payload['batch_branch']} with {payload['fix_branch']} ({payload['fix_sha'][:10]})")
    elif action == "evict":
        prefix = "[dry-run] Would evict" if payload.get("dry_run") else "Evicted"
        print(f"{prefix} {payload['evicted']['branch']} (remaining={len(payload['remaining_members'])}, needs_resail={payload['needs_resail']})")
        for key in ("label_error", "comment_error"):
            if payload.get(key): print(f"error: {payload[key]}", file=sys.stderr)
    elif action == "drop": print(f"Dropped {payload['dropped']} (removed={payload['removed']}, dock={payload['dock_count']})")

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root, user = args.repo_root.resolve(), resolve_user(args.user)
    state_path = resolve_state_path(repo_root, user, args.state_file)
    try:
        with state_lock(state_path):
            state, mutated = load_state(state_path, user=user), False
            for attr in ("max_branches", "window_minutes", "base"):
                val = getattr(args, attr)
                if val is not None and val != getattr(state, attr): setattr(state, attr, val); mutated = True
            if state.dock and prune_closed_dock_branches(state, repo_root=repo_root, run=_default_run):
                mutated = True
            if args.action == "enqueue":
                entry = enqueue_branch(state, repo_root=repo_root, branch=args.branch, title=args.title)
                save_state(state_path, state)
                member_pr = _pr_number_for_branch(entry.branch, repo_root, _default_run)
                payload: dict[str, Any] = {"enqueued": asdict(entry), "decision": asdict(evaluate_rule_b(state)), "state_file": str(state_path), "label_error": _label_pr(member_pr, LABEL_QUEUED, True, repo_root, _default_run) if member_pr is not None else ""}
            elif args.action == "status":
                had_active, adopted, pr_state = state.active_batch is not None, adopt_orphaned_batch_branch(state, repo_root=repo_root), refresh_active_batch(state, repo_root=repo_root)
                if mutated or adopted is not None or (had_active and state.active_batch is None): save_state(state_path, state)
                payload = {"user": state.user, "base": state.base, "active_batch": asdict(state.active_batch) if state.active_batch else None, "active_pr_state": pr_state, "dock": [asdict(m) for m in state.dock], "decision": asdict(evaluate_rule_b(state)), "state_file": str(state_path), "adopted": adopted, "label_drift": reconcile_labels(state, repo_root=repo_root, run=_default_run, dry_run=True)}
            elif args.action == "admit":
                refresh_active_batch(state, repo_root=repo_root)
                admit_res = admit_eligible_prs(state, repo_root=repo_root, dry_run=bool(args.dry_run))
                if not args.dry_run: save_state(state_path, state)
                payload = {**admit_res, "decision": asdict(evaluate_rule_b(state)), "state_file": str(state_path)}
            elif args.action == "sail":
                payload = sail_batch(state, repo_root=repo_root, force=bool(getattr(args, "force", False)), dry_run=bool(args.dry_run))
                if not args.dry_run: save_state(state_path, state)
            elif args.action == "tick":
                adopted, pr_state = adopt_orphaned_batch_branch(state, repo_root=repo_root), refresh_active_batch(state, repo_root=repo_root)
                admit_res = {"admitted": [], "skipped": [], "dock_count": len(state.dock)} if getattr(args, "no_admit", False) else admit_eligible_prs(state, repo_root=repo_root, dry_run=bool(args.dry_run))
                if not args.dry_run: save_state(state_path, state)
                label_fixes = [] if args.dry_run else reconcile_labels(state, repo_root=repo_root, run=_default_run)
                if not args.dry_run: _cancel_open_sailed_runs(repo_root, _default_run)
                sail_res = sail_batch(state, repo_root=repo_root, force=False, dry_run=bool(args.dry_run))
                if not args.dry_run: save_state(state_path, state)
                payload = {**sail_res, "active_pr_state": pr_state, "admitted": admit_res["admitted"], "label_fixes": label_fixes, "adopted": adopted}
            elif args.action == "fix-forward":
                payload = fix_forward(state, repo_root=repo_root, branch=args.branch, dry_run=bool(args.dry_run))
                save_state(state_path, state)
            elif args.action == "evict":
                payload = batch_bisect.evict_member(state, args.branch, repo_root=repo_root, dry_run=bool(args.dry_run))
                if not args.dry_run: save_state(state_path, state)
            elif args.action == "drop":
                removed = drop_branch(state, args.branch)
                save_state(state_path, state)
                member_pr = _pr_number_for_branch(args.branch, repo_root, _default_run)
                payload = {"dropped": args.branch, "removed": removed, "dock_count": len(state.dock), "label_error": _label_pr(member_pr, LABEL_QUEUED, False, repo_root, _default_run) if member_pr is not None else ""}
            else: raise ValueError(f"unsupported action: {args.action}")
    except (RuntimeError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
        return 1
    if args.json: print(json.dumps(payload, indent=2))
    else: _print_text(args.action, state, payload)
    if args.action == "evict" and (payload.get("label_error") or payload.get("comment_error")): return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
