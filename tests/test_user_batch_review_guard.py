from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gh_batch_merge import user_batch as ub

REPO = "example/demo-repo"

MEMBER = "a" * 40
MOVED = "b" * 40
BATCH_HEAD_TAG = "c" * 40


def _ts() -> datetime:
    return datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)


def _rollup() -> list[dict]:
    return [
        {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ]


def _pr(number: int, head: str = MEMBER, base: str = "main", branch: str = "feat/a", **extra) -> dict:
    return {"number": number, "headRefName": branch, "state": "OPEN", "isDraft": False, "baseRefName": base, "headRefOid": head, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup(), **extra}


def _state(sha: str = MEMBER) -> ub.BatchState:
    return ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(
            branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t",
            members=[ub.DockEntry(branch="feat/a", sha=sha, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=sha, review_head=sha))],
        ),
    )


def _verify(prs: list[dict], base: str = "main") -> tuple[ub.ReviewedRevision | None, str]:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["git", "-C", str(cwd), "fetch"] or "fetch" in cmd:
            return 0, "", ""
        if "rev-parse" in cmd:
            return 0, MEMBER + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs), ""
        return 0, "", ""

    return ub._verify_member_revision("feat/a", MEMBER, base, Path("."), fake_run)


def test_two_open_prs_sharing_a_head_are_not_verified(tmp_path: Path) -> None:
    assert _verify([_pr(42), _pr(43, base="release")]) == (None, "2 open PRs share head feat/a; identity ambiguous")


def test_a_pr_targeting_another_base_is_not_verified() -> None:
    assert _verify([_pr(43, base="release")]) == (None, "PR #43 targets release, not main")


def test_a_verified_pr_pins_number_base_and_full_sha() -> None:
    assert _verify([_pr(42)]) == (ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=MEMBER), "")


def test_changes_requested_blocks_batch_sailed_reconciliation(tmp_path: Path) -> None:
    edits: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([_pr(42, reviewDecision="CHANGES_REQUESTED", labels=[{"name": ub.LABEL_SAILED}])]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    problems = ub.reconcile_labels(_state(), repo_root=tmp_path, run=fake_run)
    assert problems == ["refusing batch-sailed for #42: changes requested", "removed batch-sailed from #42"]
    assert edits == [["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED]]


def test_stale_head_loses_a_batch_sailed_label(tmp_path: Path) -> None:
    edits: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([_pr(42, head=MOVED, labels=[{"name": ub.LABEL_SAILED}])]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    problems = ub.reconcile_labels(_state(), repo_root=tmp_path, run=fake_run)
    assert problems[0] == f"refusing batch-sailed for #42: member revision changed after review (pinned {MEMBER[:10]}, PR head {MOVED[:10]})"
    assert edits == [["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED]]


def test_two_prs_sharing_a_tracked_head_skip_label_reconciliation(tmp_path: Path) -> None:
    edits: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([_pr(42), _pr(43, base="release")]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    assert ub.reconcile_labels(_state(), repo_root=tmp_path, run=fake_run) == ["label reconcile skipped: open PRs share head feat/a; labels left unchanged"]
    assert edits == []


def _refresh_fake(*, member_head: str, detail_extra: dict | None = None, lookup_rc: int = 0, closed: list[str]):
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": BATCH_HEAD_TAG, "mergeCommit": {"oid": "d" * 40}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return lookup_rc, json.dumps([{"number": 42}]) if lookup_rc == 0 else "", "boom" if lookup_rc else ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps({"headRefOid": member_head, "baseRefName": "main", "labels": [], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": "", **(detail_extra or {})}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        return 0, "", ""

    return fake_run


def test_superseded_member_is_requeued_not_closed(tmp_path: Path) -> None:
    closed: list[str] = []
    state = _state()
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=_refresh_fake(member_head=MOVED, closed=closed)) == "MERGED"
    assert closed == []
    assert state.active_batch is None
    assert [(e.branch, e.sha) for e in state.dock] == [("feat/a", MEMBER)]


def test_changes_requested_member_is_not_closed_on_landing(tmp_path: Path) -> None:
    closed: list[str] = []
    state = _state()
    run = _refresh_fake(member_head=MEMBER, detail_extra={"reviewDecision": "CHANGES_REQUESTED"}, closed=closed)
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == []
    assert state.active_batch is None
    assert state.dock == []


def test_failed_member_lookup_keeps_the_active_batch(tmp_path: Path) -> None:
    closed: list[str] = []
    state = _state()
    with pytest.raises(RuntimeError, match="PR lookup failed or ambiguous for feat/a"):
        ub.refresh_active_batch(state, repo_root=tmp_path, run=_refresh_fake(member_head=MEMBER, lookup_rc=1, closed=closed))
    assert closed == []
    assert state.active_batch is not None and state.dock == []


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


def _squash_lifecycle(tmp_path: Path, *, extra_in_squash: bool) -> tuple[Path, str, str]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "base"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feat/a")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: a")
    member = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "checkout", "main"); _git(work, "checkout", "-b", "batch/jaxver-x")
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge feat/a", member)
    batch_head = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "batch/jaxver-x")
    _git(work, "checkout", "main"); _git(work, "merge", "--squash", "batch/jaxver-x")
    if extra_in_squash:
        (work / "unreviewed.txt").write_text("x\n", encoding="utf-8"); _git(work, "add", ".")
    _git(work, "commit", "-m", "feat: a (#9)")
    squash = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-q", "feat/a")
    return work, member, batch_head + "|" + squash


def _real_git_run(tmp_path: Path, member: str, batch_head: str, squash: str, closed: list[str]):
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": batch_head, "mergeCommit": {"oid": squash}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 42}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps({"headRefOid": member, "baseRefName": "main", "labels": [], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        return 0, "", ""

    return fake_run


def test_squash_landed_member_is_closed_by_receipt_on_real_git_history(tmp_path: Path) -> None:
    work, member, heads = _squash_lifecycle(tmp_path, extra_in_squash=False)
    batch_head, squash = heads.split("|")
    closed: list[str] = []
    state = _state(member)
    assert ub.refresh_active_batch(state, repo_root=work, run=_real_git_run(tmp_path, member, batch_head, squash, closed)) == "MERGED"
    assert closed == ["42"]
    assert state.active_batch is None and state.dock == []


def test_squash_with_unreviewed_extra_change_does_not_land_the_member(tmp_path: Path) -> None:
    work, member, heads = _squash_lifecycle(tmp_path, extra_in_squash=True)
    batch_head, squash = heads.split("|")
    closed: list[str] = []
    state = _state(member)
    ub.refresh_active_batch(state, repo_root=work, run=_real_git_run(tmp_path, member, batch_head, squash, closed))
    assert closed == []
    assert [(e.branch, e.sha) for e in state.dock] == [("feat/a", member)]

def _real_runner(member: str, batch_head: str, squash: str, closed: list[str], edits: list[list[str]], *, detail_extra: dict | None = None, detail_base: str = "main"):
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": batch_head, "mergeCommit": {"oid": squash}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 42}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            detail = {"headRefOid": member, "baseRefName": detail_base, "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}
            detail.update(detail_extra or {})
            return 0, json.dumps(detail), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""
    return fake_run


def _advanced_base_lifecycle(tmp_path: Path) -> tuple[Path, str, str, str]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "base"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feat/a")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: a")
    member = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "checkout", "main"); _git(work, "checkout", "-b", "batch/jaxver-x")
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge feat/a", member)
    batch_head = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "batch/jaxver-x")
    _git(work, "checkout", "main")
    (work / "main-only.txt").write_text("unrelated\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "chore: unrelated base advance"); _git(work, "push", "origin", "main")
    _git(work, "merge", "--squash", "batch/jaxver-x")
    _git(work, "commit", "-m", "feat: a (#9)")
    squash = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-q", "feat/a")
    return work, member, batch_head, squash


def test_advanced_base_squash_lands_member_by_delta(tmp_path: Path) -> None:
    work, member, batch_head, squash = _advanced_base_lifecycle(tmp_path)
    closed: list[str] = []
    edits: list[list[str]] = []
    state = _state(member)
    assert ub.refresh_active_batch(state, repo_root=work, run=_real_runner(member, batch_head, squash, closed, edits)) == "MERGED"
    assert closed == ["42"]
    assert state.active_batch is None and state.dock == []
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED] in edits


def test_missing_member_delta_requeues_with_queued_label(tmp_path: Path) -> None:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "base"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feat/a")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: a")
    member = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "checkout", "main"); _git(work, "checkout", "-b", "batch/jaxver-x")
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge feat/a", member)
    batch_head = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "batch/jaxver-x")
    _git(work, "checkout", "main")
    (work / "unrelated.txt").write_text("x\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "chore: unrelated"); _git(work, "push", "origin", "main")
    squash = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "feat/a")
    closed: list[str] = []
    edits: list[list[str]] = []
    state = _state(member)
    assert ub.refresh_active_batch(state, repo_root=work, run=_real_runner(member, batch_head, squash, closed, edits)) == "MERGED"
    assert closed == []
    assert [(e.branch, e.sha) for e in state.dock] == [("feat/a", member)]
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "42", "--add-label", ub.LABEL_QUEUED] in edits


def _unit_runner(member: str, closed: list[str], edits: list[list[str]], *, detail_extra: dict | None = None, detail_base: str = "main"):
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return 0, "", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": BATCH_HEAD_TAG, "mergeCommit": {"oid": "d" * 40}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 42}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            detail = {"headRefOid": member, "baseRefName": detail_base, "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}
            detail.update(detail_extra or {})
            return 0, json.dumps(detail), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""
    return fake_run


def test_retargeted_same_sha_member_is_not_closed(tmp_path: Path) -> None:
    closed: list[str] = []
    edits: list[list[str]] = []
    state = _state()
    run = _unit_runner(MEMBER, closed, edits, detail_base="release")
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == []
    assert state.active_batch is None and state.dock == []
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "42", "--add-label", ub.LABEL_QUEUED] not in edits


def test_veto_leaves_pr_open_and_healthy_next_dock_sails(tmp_path: Path) -> None:
    closed: list[str] = []
    edits: list[list[str]] = []
    state = _state()
    state.dock = [ub.DockEntry(branch="feat/b", sha="b" * 40, title="feat: b", enqueued_at=_ts().isoformat())]
    run = _unit_runner(MEMBER, closed, edits, detail_extra={"reviewDecision": "CHANGES_REQUESTED"})
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == []
    assert state.active_batch is None
    assert [e.branch for e in state.dock] == ["feat/b"]

    def sail_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd == list(ub.WORKTREE_SETUP_COMMAND):
            return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
                return 0, "b" * 40 + "\n", ""
            if "diff" in cmd:
                return 0, "src/pkg/batch.py\n", ""
            if "log" in cmd:
                return 0, "feat: b\n", ""
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            if "statusCheckRollup" in " ".join(cmd):
                return 0, json.dumps([{"number": 43, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": "b" * 40, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()}]), ""
            return 0, json.dumps([{"number": 43, "body": "", "state": "OPEN"}]), ""
        if cmd[:3] == ["gh", "pr", "create"]:
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(), run=sail_run)
    assert result["sailed"] is True
    assert state.active_batch is not None and [m.branch for m in state.active_batch.members] == ["feat/b"]


def test_valid_stacked_child_sails_with_tracked_base_dependency(tmp_path: Path) -> None:
    prs = {"feat/a": (42, "a" * 40, "main"), "feat/child": (43, "b" * 40, "feat/a")}
    edits: list[list[str]] = []

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd == list(ub.WORKTREE_SETUP_COMMAND):
            return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
                branch = str(cmd[-1]).removeprefix("origin/").removesuffix("^{commit}")
                return 0, prs[branch][1] + "\n", ""
            if "diff" in cmd:
                return 0, "src/pkg/batch.py\n", ""
            if "log" in cmd:
                return 0, "feat: stacked\n", ""
            return 0, "Merge made\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            number, sha, base = prs[head]
            if "body" in " ".join(cmd):
                return 0, json.dumps([{"number": number, "body": "", "state": "OPEN"}]), ""
            return 0, json.dumps([{"number": number, "state": "OPEN", "isDraft": False, "baseRefName": base, "headRefOid": sha, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()}]), ""
        if cmd[:3] == ["gh", "pr", "create"]:
            return 0, "https://github.com/o/r/pull/9\n", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[
        ub.DockEntry(branch="feat/a", sha="a" * 40, title="feat: a", enqueued_at=_ts().isoformat()),
        ub.DockEntry(branch="feat/child", sha="b" * 40, title="feat: child", enqueued_at=_ts().isoformat()),
    ])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(), run=run)
    assert result["sailed"] is True
    assert [m.branch for m in state.active_batch.members] == ["feat/a", "feat/child"]
    assert ["gh", "pr", "edit", "42", "--add-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "43", "--add-label", ub.LABEL_SAILED] in edits

    bad_prs = {"feat/a": (42, "a" * 40, "main"), "feat/child": (43, "b" * 40, "feat/other")}

    def bad_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            number, sha, base = bad_prs[head]
            return 0, json.dumps([{"number": number, "state": "OPEN", "isDraft": False, "baseRefName": base, "headRefOid": sha, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()}]), ""
        if cmd[0] in {"git", "/usr/bin/git"} and "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            branch = str(cmd[-1]).removeprefix("origin/").removesuffix("^{commit}")
            return 0, bad_prs[branch][1] + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"} and "merge-base" in cmd:
            return 1, "", ""
        return run(cmd, cwd)

    bad_state = ub.BatchState(user="jaxver", max_branches=1, dock=list(state.active_batch.members) if state.active_batch else [])
    bad_state.dock = [ub.DockEntry(branch="feat/a", sha="a" * 40, title="feat: a", enqueued_at=_ts().isoformat()), ub.DockEntry(branch="feat/child", sha="b" * 40, title="feat: child", enqueued_at=_ts().isoformat())]
    with pytest.raises(RuntimeError, match="refusing sail: member feat/child PR #43 targets feat/other, not main"):
        ub.sail_batch(bad_state, repo_root=tmp_path, force=True, now=_ts(), run=bad_run)


def test_orphan_adoption_verifies_stale_pin_before_opening_pr(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    tip = "d8b9ef316acf485217e8da6c1f57b1046000f94e"
    creates: list[list[str]] = []

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "abc123\trefs/heads/batch/jaxver-20261205-130000\n", ""
        if "--format=%ct" in cmd:
            return 0, str(int(_ts().timestamp())) + "\n", ""
        if "fetch" in joined:
            return 0, "", ""
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, tip + "\n", ""
        if "log" in joined and "--format=%s" in cmd:
            return 0, f"chore(batch): merge fix/x ({pinned})\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            if head == "fix/x":
                return 0, json.dumps([{"number": 105, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": tip, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": []}]), ""
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            creates.append(list(cmd))
        return 0, "", ""

    member = ub.DockEntry(branch="fix/x", sha=pinned, title="fix: x", enqueued_at=_ts().isoformat())
    state = ub.BatchState(user="jaxver", dock=[member])
    adopted = ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(), run=run)
    assert adopted is None
    assert creates == []
    assert state.active_batch is None
    assert state.dock == [member]


def test_fix_forward_merge_refresh_end_to_end_with_good_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "base"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feat/a")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: a")
    member = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "checkout", "main"); _git(work, "checkout", "-b", "batch/jaxver-x")
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge feat/a", member)
    batch_head = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "batch/jaxver-x")
    _git(work, "checkout", "main"); _git(work, "checkout", "-b", "fix/ff")
    (work / "ff.txt").write_text("ff\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "fix: ff")
    fix_sha = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "fix/ff")
    _git(work, "fetch", "origin")
    _git(work, "checkout", "-q", "feat/a")

    details = {
        42: {"headRefOid": member, "baseRefName": "main", "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()},
        43: {"headRefOid": fix_sha, "baseRefName": "main", "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()},
    }
    edits: list[list[str]] = []

    def ff_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd == list(ub.WORKTREE_SETUP_COMMAND) or Path(str(cmd[0])).name.startswith("python"):
            return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            if "body" in cmd:
                return 0, ub.render_batch_pr_body("batch/jaxver-x", [ub.DockEntry(branch="feat/a", sha=member, title="feat: a", enqueued_at=_ts().isoformat())], "main", [], []), ""
            return 0, json.dumps({"state": "OPEN", "url": "u", "headRefOid": batch_head}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            if head == "fix/ff":
                item = dict(details[43], number=43, state="OPEN", isDraft=False, body="")
                return 0, json.dumps([item]), ""
            return 0, "[]", ""
        if cmd[:4] == ["gh", "pr", "view", "43"]:
            return 0, json.dumps(details[43]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", tuple(list(ub.WORKTREE_SETUP_COMMAND)))
    state = ub.BatchState(user="jaxver", active_batch=ub.ActiveBatch(
        branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at=_ts().isoformat(),
        members=[ub.DockEntry(branch="feat/a", sha=member, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=member, review_head=member))],
    ))
    result = ub.fix_forward(state, repo_root=work, branch="fix/ff", now=_ts(), run=ff_run)
    assert result["fixed_forward"] is True
    assert [e.branch for e in state.active_batch.fix_forwards] == ["fix/ff"]
    assert ["gh", "pr", "edit", "43", "--add-label", ub.LABEL_SAILED] in edits
    _git(work, "fetch", "origin", "batch/jaxver-x")
    merged_batch_head = _git(work, "rev-parse", "origin/batch/jaxver-x")
    _git(work, "checkout", "main")
    _git(work, "merge", "--squash", "origin/batch/jaxver-x")
    _git(work, "commit", "-m", "feat: a (#9)")
    squash = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "main")
    closed: list[str] = []

    def refresh_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": merged_batch_head, "mergeCommit": {"oid": squash}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            return 0, json.dumps([{"number": 42 if head == "feat/a" else 43}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps(dict(details[42], labels=[{"name": ub.LABEL_SAILED}])), ""
        if cmd[:4] == ["gh", "pr", "view", "43"]:
            return 0, json.dumps(dict(details[43], labels=[{"name": ub.LABEL_SAILED}])), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        return 0, "", ""

    assert ub.refresh_active_batch(state, repo_root=work, run=refresh_run) == "MERGED"
    assert sorted(closed) == ["42", "43"]
    assert state.active_batch is None and state.dock == []

    unreviewed_details = {43: dict(details[43], statusCheckRollup=[])}
    def bad_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd == list(ub.WORKTREE_SETUP_COMMAND):
            return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
                return 0, fix_sha + "\n", ""
            if "log" in cmd:
                return 0, "fix: ff\n", ""
            return 0, "", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "OPEN", "url": "u"}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([dict(unreviewed_details[43], number=43, state="OPEN", isDraft=False)]), ""
        return 0, "", ""

    bad_state = ub.BatchState(user="jaxver", active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at=_ts().isoformat(), members=[]))
    with pytest.raises(RuntimeError, match="refusing fix-forward of fix/ff"):
        ub.fix_forward(bad_state, repo_root=tmp_path, branch="fix/ff", run=bad_run)



def test_unknown_landing_receipt_requeues_member_without_closing(tmp_path: Path) -> None:
    closed: list[str] = []
    edits: list[list[str]] = []

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return (0 if "fetch" in cmd else 1), "", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u"}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 42}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps({"headRefOid": MEMBER, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = _state()
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == []
    assert state.active_batch is None
    assert [(e.branch, e.sha) for e in state.dock] == [("feat/a", MEMBER)]
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "42", "--add-label", ub.LABEL_QUEUED] in edits


def test_real_stale_ocr_marker_on_3310_still_verifies_eb6e67d8_once_per_pr() -> None:
    stale = "5ce17d906ed099e56678df3e1c64a57673b5405b"
    head = "eb6e67d8c770d120eb1ab91ac8759144e8e529e8"
    marker = {"author": {"login": "github-actions[bot]"}, "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{stale}"}} ocr-review-state -->'}
    pr = _pr(3310, head=head, branch="fix/batch-reviewed-revision-guard")
    pr["comments"] = [marker]

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "rev-parse" in cmd:
            return 0, head + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([pr]), ""
        return 0, "", ""

    assert ub._verify_member_revision("fix/batch-reviewed-revision-guard", head, "main", Path("."), fake_run) == (ub.ReviewedRevision(repo=REPO, number=3310, base="main", sha=head, review_head=head), "")
    pr["comments"] = [{**marker, "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{head}"}} ocr-review-state -->'}]
    assert ub._verify_member_revision("fix/batch-reviewed-revision-guard", head, "main", Path("."), fake_run) == (ub.ReviewedRevision(repo=REPO, number=3310, base="main", sha=head, review_head=head), "")
    pr["comments"] = [{**marker, "body": '<!-- ocr-review-state {"last_reviewed_head":""} ocr-review-state -->'}]
    assert ub._verify_member_revision("fix/batch-reviewed-revision-guard", head, "main", Path("."), fake_run) == (None, "ocr review head unknown")
    pr["comments"] = [{**marker, "body": "<!-- ocr-review-state not-json ocr-review-state -->"}]
    assert ub._verify_member_revision("fix/batch-reviewed-revision-guard", head, "main", Path("."), fake_run) == (None, "ocr review head unknown")


def test_persisted_receipt_missing_or_mismatched_never_closes_member(tmp_path: Path) -> None:
    for review_head, expected in (("", "review receipt head missing"), (MOVED, f"review receipt head mismatch (recorded {MOVED[:10]}, head {MEMBER[:10]})")):
        closed: list[str] = []
        state = _state()
        state.active_batch.members[0].reviewed = ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=review_head)
        assert ub.refresh_active_batch(state, repo_root=tmp_path, run=_refresh_fake(member_head=MEMBER, closed=closed)) == "MERGED"
        assert closed == []
        assert state.active_batch is None
        assert state.dock == []
        entry = ub.DockEntry(branch="feat/a", sha=MEMBER, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=review_head))
        assert expected == ub._member_identity_blocker(entry, _pr(42), number=42, repo=REPO)


def test_closed_original_pr_with_same_head_replacement_is_not_closed(tmp_path: Path) -> None:
    closed: list[str] = []
    edits: list[list[str]] = []

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return (0 if "merge-base" in cmd else 0), "", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": BATCH_HEAD_TAG, "mergeCommit": {"oid": "d" * 40}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 43}]), ""
        if cmd[:4] == ["gh", "pr", "view", "43"]:
            return 0, json.dumps({"number": 43, "headRefOid": MEMBER, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = _state()
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == []
    assert state.active_batch is None
    assert [(e.branch, e.sha, e.reviewed) for e in state.dock] == [("feat/a", MEMBER, None)]
    assert ["gh", "pr", "edit", "43", "--remove-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "43", "--add-label", ub.LABEL_QUEUED] in edits


def test_retarget_to_another_tracked_base_is_never_closed(tmp_path: Path) -> None:
    other = "b" * 40
    closed: list[str] = []
    edits: list[list[str]] = []
    active = ub.ActiveBatch(
        branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t",
        members=[
            ub.DockEntry(branch="feat/a", sha=MEMBER, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=MEMBER)),
            ub.DockEntry(branch="feat/b", sha=other, title="feat: b", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=43, base="main", sha=other, review_head=other)),
        ],
    )

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return 0, "", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": BATCH_HEAD_TAG, "mergeCommit": {"oid": "d" * 40}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            branch = cmd[cmd.index("--head") + 1]
            return 0, json.dumps([{"number": 42 if branch == "feat/a" else 43}]), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps({"number": 42, "headRefOid": MEMBER, "baseRefName": "feat/b", "labels": [{"name": ub.LABEL_SAILED}, {"name": ub.LABEL_QUEUED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}), ""
        if cmd[:4] == ["gh", "pr", "view", "43"]:
            return 0, json.dumps({"number": 43, "headRefOid": other, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", active_batch=active)
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=run) == "MERGED"
    assert closed == ["43"]
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_QUEUED] in edits
    assert state.dock == []


def test_reviewed_identity_roundtrips_and_legacy_state_reconciles_conservatively(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = _state()
    ub.save_state(path, state)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["active_batch"]["members"][0]["reviewed"]["review_head"] == MEMBER
    assert ub.load_state(path, user="jaxver") == state
    raw["active_batch"]["members"][0].pop("reviewed")
    path.write_text(json.dumps(raw), encoding="utf-8")
    legacy = ub.load_state(path, user="jaxver")
    assert legacy.active_batch.members[0].reviewed is None
    closed: list[str] = []
    edits: list[list[str]] = []
    assert ub.refresh_active_batch(legacy, repo_root=tmp_path, run=_unit_runner(MEMBER, closed, edits)) == "MERGED"
    assert closed == []
    assert [(e.branch, e.sha, e.reviewed) for e in legacy.dock] == [("feat/a", MEMBER, None)]
    assert legacy.active_batch is None


def test_unresolved_repository_identity_fails_closed_everywhere(tmp_path: Path) -> None:
    closed: list[str] = []
    edits: list[list[str]] = []

    def no_repo(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 1, "", "not a git repository"
        if "rev-parse" in cmd:
            return 0, MEMBER + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([_pr(42)]), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    assert ub._verify_member_revision("feat/a", MEMBER, "main", Path("."), no_repo) == (None, "PR repository unknown")
    state = _state()
    assert ub.refresh_active_batch(state, repo_root=tmp_path, run=no_repo) == "UNKNOWN"
    assert state.active_batch is not None and closed == []
    assert ub.reconcile_labels(_state(), repo_root=tmp_path, run=no_repo) == ["label reconcile skipped: repository identity unknown; labels left unchanged"]
    assert edits == []
    with pytest.raises(RuntimeError, match="refusing batch admission: repository identity unknown"):
        ub.admit_eligible_prs(ub.BatchState(user="jaxver"), repo_root=tmp_path, run=no_repo)


def test_reviewed_repository_identity_is_required_and_matched(tmp_path: Path) -> None:
    def verify(expected: ub.ReviewedRevision) -> tuple[ub.ReviewedRevision | None, str]:
        def run(cmd, cwd):
            if cmd[:3] == ["gh", "repo", "view"]:
                return 0, REPO + "\n", ""
            if "rev-parse" in cmd:
                return 0, MEMBER + "\n", ""
            if cmd[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([_pr(42)]), ""
            return 0, "", ""

        return ub._verify_member_revision("feat/a", MEMBER, "main", Path("."), run, expected=expected)

    assert verify(ub.ReviewedRevision(number=42, base="main", sha=MEMBER, review_head=MEMBER)) == (None, "reviewed repository identity missing")
    assert verify(ub.ReviewedRevision(repo="other/repo", number=42, base="main", sha=MEMBER, review_head=MEMBER)) == (None, f"PR repository changed (recorded other/repo, found {REPO})")
    assert verify(ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=MEMBER)) == (ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=MEMBER, review_head=MEMBER), "")

    for identity, blocker in (
        (ub.ReviewedRevision(number=42, base="main", sha=MEMBER, review_head=MEMBER), "reviewed repository identity missing"),
        (ub.ReviewedRevision(repo="other/repo", number=42, base="main", sha=MEMBER, review_head=MEMBER), f"PR repository changed (recorded other/repo, found {REPO})"),
    ):
        closed: list[str] = []
        state = _state()
        state.active_batch.members[0].reviewed = identity
        assert ub.refresh_active_batch(state, repo_root=tmp_path, run=_refresh_fake(member_head=MEMBER, closed=closed)) == "MERGED"
        assert closed == [] and state.active_batch is None and state.dock == []

        reconcile_closed: list[str] = []
        reconcile_edits: list[list[str]] = []

        def reconcile_run(cmd, cwd):
            if cmd[:3] == ["gh", "repo", "view"]:
                return 0, REPO + "\n", ""
            if cmd[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([{"number": 42, "headRefName": "feat/a", "headRefOid": MEMBER, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""}]), ""
            if cmd[:3] == ["gh", "pr", "close"]:
                reconcile_closed.append(cmd[3])
            if cmd[:3] == ["gh", "pr", "edit"]:
                reconcile_edits.append(list(cmd))
            return 0, "", ""

        refused = ub.reconcile_labels(_state_with(identity), repo_root=tmp_path, run=reconcile_run)
        assert refused == [f"refusing batch-sailed for #42: {blocker}", "removed batch-sailed from #42"]
        assert reconcile_closed == [] and reconcile_edits == [["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_SAILED]]


def _state_with(identity: ub.ReviewedRevision) -> ub.BatchState:
    return ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(
            branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t",
            members=[ub.DockEntry(branch="feat/a", sha=identity.sha, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=identity)],
        ),
    )


def test_stacked_child_first_dock_sails_parent_first_on_real_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "base"); _git(work, "push", "origin", "main")
    _git(work, "checkout", "-b", "feat/a")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: a")
    parent = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "checkout", "-b", "feat/child")
    (work / "child.txt").write_text("child\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: child")
    child = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/child")
    _git(work, "checkout", "-q", "main")

    prs = {"feat/a": (42, parent, "main"), "feat/child": (43, child, "feat/a")}
    edits: list[list[str]] = []
    created: list[list[str]] = []
    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", ("true",))

    def sail_run(cmd, cwd):
        if cmd == list(ub.WORKTREE_SETUP_COMMAND):
            return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        joined = " ".join(cmd)
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            number, sha, base = prs[cmd[cmd.index("--head") + 1]]
            if "body" in joined:
                return 0, json.dumps([{"number": number, "body": "", "state": "OPEN"}]), ""
            return 0, json.dumps([{"number": number, "state": "OPEN", "isDraft": False, "baseRefName": base, "headRefOid": sha, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": _rollup()}]), ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(list(cmd))
            return 0, "https://github.com/o/r/pull/9\n", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[
        ub.DockEntry(branch="feat/child", sha=child, title="feat: child", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=43, base="feat/a", sha=child, review_head=child)),
        ub.DockEntry(branch="feat/a", sha=parent, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=parent, review_head=parent)),
    ])
    result = ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=sail_run)
    assert result["sailed"] is True
    assert [m.branch for m in state.active_batch.members] == ["feat/a", "feat/child"]
    assert state.dock == []
    assert created and created[0][created[0].index("--head") + 1] == state.active_batch.branch
    assert ["gh", "pr", "edit", "42", "--add-label", ub.LABEL_SAILED] in edits
    assert ["gh", "pr", "edit", "43", "--add-label", ub.LABEL_SAILED] in edits

    batch_branch = state.active_batch.branch
    _git(work, "fetch", "origin", batch_branch)
    batch_head = _git(work, "rev-parse", f"origin/{batch_branch}")
    _git(work, "checkout", "main")
    _git(work, "merge", "--squash", f"origin/{batch_branch}")
    _git(work, "commit", "-m", "batch: land stacked")
    squash = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "main")

    closed: list[str] = []
    details = {
        42: {"headRefOid": parent, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""},
        43: {"headRefOid": child, "baseRefName": "feat/a", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _rollup(), "comments": [], "reviewDecision": ""},
    }

    def refresh_run(cmd, cwd):
        if cmd[0] in {"git", "/usr/bin/git"}:
            return ub._default_run(cmd, cwd)
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u", "headRefOid": batch_head, "mergeCommit": {"oid": squash}}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": prs[cmd[cmd.index("--head") + 1]][0]}]), ""
        if cmd[:4] in (["gh", "pr", "view", "42"], ["gh", "pr", "view", "43"]):
            return 0, json.dumps(details[int(cmd[3])]), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        return 0, "", ""

    assert ub.refresh_active_batch(state, repo_root=work, run=refresh_run) == "MERGED"
    assert sorted(closed) == ["42", "43"]
    assert state.active_batch is None and state.dock == []


def _stale_marker_pr(head: str, base: str = "main", labels: list[str] | None = None, review_decision: str = "", *, comments: list[dict] | None = None, rollup: list[dict] | None = None) -> dict:
    return {"number": 42, "headRefName": "feat/a", "state": "OPEN", "isDraft": False, "baseRefName": base, "headRefOid": head, "labels": [{"name": name} for name in (labels or [])], "reviewDecision": review_decision, "statusCheckRollup": rollup if rollup is not None else _rollup(), "comments": comments if comments is not None else [
        {"author": {"login": "github-actions[bot]"}, "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{"1" * 40}"}} ocr-review-state -->'}
    ]}


def test_real_git_landed_member_with_stale_marker_reconciles_without_deadlock(tmp_path: Path) -> None:
    work, member, _ = _squash_lifecycle(tmp_path, extra_in_squash=False)
    _git(work, "fetch", "origin", "main")
    sail_wt = tmp_path / "sail-wt"
    _git(work, "worktree", "add", "--detach", str(sail_wt), "origin/main")
    closed, edits = [], []
    pr = _stale_marker_pr(member, labels=[ub.LABEL_QUEUED])

    def gh_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]: return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}: return ub._default_run(cmd, cwd)
        if cmd[:3] == ["gh", "pr", "list"]:
            if "statusCheckRollup" in " ".join(cmd): return 0, json.dumps([pr]), ""
            return 0, json.dumps([{"number": 42, "state": "OPEN", "headRefOid": member, "baseRefName": "main", "labels": pr["labels"]}]), ""
        if cmd[:3] == ["gh", "pr", "edit"]: edits.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "close"]: closed.append(cmd[3])
        return 0, "", ""

    dock = [ub.DockEntry(branch="feat/a", sha=member, title="feat: a", enqueued_at=_ts().isoformat())]
    included, conflicts, landed, reviewed, reconcile_errors = ub._merge_members(sail_wt, dock, "merge", "main", work, run=gh_run)
    assert included == [] and conflicts == [] and reconcile_errors == [] and [m.branch for m in landed] == ["feat/a"]
    assert closed == ["42"]
    assert ["gh", "pr", "edit", "42", "--remove-label", ub.LABEL_QUEUED] in edits


def test_real_git_unlanded_post_landing_moved_tip_is_not_reconciled_as_landed(tmp_path: Path) -> None:
    work, member, _ = _squash_lifecycle(tmp_path, extra_in_squash=False)
    _git(work, "checkout", "-q", "feat/a")
    (work / "new.txt").write_text("new\n", encoding="utf-8")
    _git(work, "add", "."); _git(work, "commit", "-m", "feat: unlanded follow-up")
    moved = _git(work, "rev-parse", "HEAD"); _git(work, "push", "origin", "feat/a")
    _git(work, "fetch", "origin", "main")
    sail_wt = tmp_path / "sail-wt"
    _git(work, "worktree", "add", "--detach", str(sail_wt), "origin/main")
    closed, edits, merges = [], [], []
    pr = _stale_marker_pr(moved, labels=[ub.LABEL_QUEUED])

    def gh_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]: return 0, REPO + "\n", ""
        if cmd[0] in {"git", "/usr/bin/git"}:
            if "merge" in cmd and "--abort" not in cmd and "--no-ff" in cmd: merges.append(cmd[-1])
            return ub._default_run(cmd, cwd)
        if cmd[:3] == ["gh", "pr", "list"]:
            if "statusCheckRollup" in " ".join(cmd): return 0, json.dumps([pr]), ""
            return 0, json.dumps([{"number": 42, "state": "OPEN", "headRefOid": moved, "baseRefName": "main", "labels": pr["labels"]}]), ""
        if cmd[:3] == ["gh", "pr", "edit"]: edits.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "close"]: closed.append(cmd[3])
        return 0, "", ""

    dock = [ub.DockEntry(branch="feat/a", sha=member, title="feat: a", enqueued_at=_ts().isoformat())]
    included, conflicts, landed, reviewed, reconcile_errors = ub._merge_members(sail_wt, dock, "merge", "main", work, run=gh_run)
    assert landed == [] and reconcile_errors == [] and closed == [] and merges == [moved]
    assert [m.branch for m in included] == ["feat/a"]


def _reconcile_sail_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work, member, _ = _squash_lifecycle(tmp_path, extra_in_squash=False)
    _git(work, "fetch", "origin", "main")
    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", ("true",))
    mode = {"list": "open", "close_rc": 0, "edit_rc": 0, "head": member, "state": "OPEN"}
    calls = {"closed": [], "edits": []}

    def run(cmd, cwd):
        if cmd == ["true"]: return 0, "", ""
        if cmd[0] in {"git", "/usr/bin/git"}: return ub._default_run(cmd, cwd)
        if cmd[:3] == ["gh", "repo", "view"]: return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd and cmd[cmd.index("--head") + 1] == "feat/a":
            if mode["list"] == "lookup_error": return 1, "", "lookup boom"
            return 0, json.dumps([{"number": 42, "state": mode["state"], "headRefName": "feat/a", "headRefOid": mode["head"], "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}]}]), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            calls["closed"].append(cmd[3])
            return mode["close_rc"], "", "close boom" if mode["close_rc"] else ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            calls["edits"].append(list(cmd))
            return mode["edit_rc"], "", "edit boom" if mode["edit_rc"] else ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[ub.DockEntry(branch="feat/a", sha=member, title="feat: a", enqueued_at=_ts().isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha=member, review_head=member))])
    return work, member, state, mode, calls, run


def test_sail_retains_landed_member_when_lookup_fails_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, member, state, mode, calls, run = _reconcile_sail_fixture(tmp_path, monkeypatch)
    mode["list"] = "lookup_error"
    with pytest.raises(RuntimeError, match="refusing sail: landed member reconciliation unconfirmed: feat/a: PR lookup failed"):
        ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert [e.branch for e in state.dock] == ["feat/a"] and state.dock[0].reviewed is not None and calls["closed"] == []
    mode["list"] = "open"
    result = ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert result["sailed"] is False and [m["branch"] for m in result["reconciled"]] == ["feat/a"]
    assert state.dock == [] and calls["closed"] == ["42"]


@pytest.mark.parametrize(("mode_key", "expected_error"), [("close_rc", "gh pr close 42 failed: close boom"), ("edit_rc", "gh pr edit 42 --remove-label batch-queued failed: edit boom")])
def test_sail_retains_landed_member_on_close_or_label_failure_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode_key: str, expected_error: str) -> None:
    work, member, state, mode, calls, run = _reconcile_sail_fixture(tmp_path, monkeypatch)
    mode[mode_key] = 1
    with pytest.raises(RuntimeError, match=expected_error):
        ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert [e.branch for e in state.dock] == ["feat/a"] and state.dock[0].reviewed is not None
    mode[mode_key] = 0
    result = ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert result["sailed"] is False and [m["branch"] for m in result["reconciled"]] == ["feat/a"]
    assert state.dock == []


def test_sail_retains_landed_member_when_current_tip_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, member, state, mode, calls, run = _reconcile_sail_fixture(tmp_path, monkeypatch)
    mode["head"] = "f" * 40
    with pytest.raises(RuntimeError, match="is not the landed tip"):
        ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert [e.branch for e in state.dock] == ["feat/a"] and calls["closed"] == []
    mode["head"] = member
    result = ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert result["sailed"] is False and state.dock == [] and calls["closed"] == ["42"]


def test_sail_reconciles_verified_already_closed_member_without_closing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, member, state, mode, calls, run = _reconcile_sail_fixture(tmp_path, monkeypatch)
    mode["state"] = "CLOSED"
    result = ub.sail_batch(state, repo_root=work, force=True, now=_ts(), run=run)
    assert result["sailed"] is False and [m["branch"] for m in result["reconciled"]] == ["feat/a"]
    assert state.dock == [] and calls["closed"] == []


@pytest.mark.parametrize(("pr", "expected"), [
    (_stale_marker_pr(MEMBER, labels=["hold"]), "hold label present"),
    (_stale_marker_pr(MEMBER, review_decision="CHANGES_REQUESTED"), "changes requested"),
    (_stale_marker_pr(MEMBER, base="release"), "PR #42 targets release, not main"),
    (_stale_marker_pr(MEMBER, comments=[], rollup=[{"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"}]), "ocr-review not passed"),
])
def test_once_per_pr_policy_keeps_red_controls_blocked(pr: dict, expected: str) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]: return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]: return 0, json.dumps([pr]), ""
        if "rev-parse" in cmd: return 0, MEMBER + "\n", ""
        return 0, "", ""

    assert ub._verify_member_revision("feat/a", MEMBER, "main", Path("."), fake_run) == (None, expected)
