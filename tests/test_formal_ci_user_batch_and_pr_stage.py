from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from gh_batch_merge import user_batch

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)


def _entry(branch: str, age_minutes: float) -> user_batch.DockEntry:
    enqueued = (NOW - timedelta(minutes=age_minutes)).isoformat()
    return user_batch.DockEntry(branch=branch, sha="abc1234", title=branch, enqueued_at=enqueued)


def test_active_batch_blocks_sailing() -> None:
    state = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        active_batch=user_batch.ActiveBatch(
            branch="batch/alice-1",
            pr_number=101,
            pr_url="https://example.invalid/pull/101",
            opened_at="",
        ),
        dock=[_entry("feat/a", 60), _entry("feat/b", 20)],
    )
    decision = user_batch.evaluate_rule_b(state, now=NOW, force=False)
    assert decision.should_sail is False
    assert decision.join_active is False
    assert user_batch.evaluate_rule_b(state, now=NOW, force=True).should_sail is False


def test_empty_dock_blocks_sailing() -> None:
    state = user_batch.BatchState(user="alice", max_branches=2, window_minutes=30, dock=[])
    assert user_batch.evaluate_rule_b(state, now=NOW, force=False).should_sail is False
    assert user_batch.evaluate_rule_b(state, now=NOW, force=True).should_sail is False


def test_grace_window_holds_threshold_sail() -> None:
    fresh = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        dock=[_entry("feat/a", 45), _entry("feat/b", user_batch.SAIL_GRACE_MINUTES - 2)],
    )
    assert user_batch.evaluate_rule_b(fresh, now=NOW, force=False).should_sail is False
    assert user_batch.evaluate_rule_b(fresh, now=NOW, force=True).should_sail is True

    elapsed = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        dock=[_entry("feat/a", 45), _entry("feat/b", user_batch.SAIL_GRACE_MINUTES + 1)],
    )
    assert user_batch.evaluate_rule_b(elapsed, now=NOW, force=False).should_sail is True


def test_stale_orphan_branch_is_never_adopted(tmp_path: Path) -> None:
    stale_ts = int((NOW - timedelta(seconds=user_batch.STALE_ADOPTION_MAX_AGE_S + 60)).timestamp())
    state = user_batch.BatchState(user="alice", dock=[_entry("feat/a", 5)])

    def fake_run(cmd: Sequence[str], _cwd: Path | None) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "deadbeef\trefs/heads/batch/alice-old\n", ""
        if "fetch" in joined:
            return 0, "", ""
        if "log --format=%s origin/main..origin/batch/alice-old" in joined:
            return 0, "chore(batch): merge feat/a (abc1234)\n", ""
        if "log -1 --format=%ct" in joined:
            return 0, f"{stale_ts}\n", ""
        raise AssertionError(f"unexpected command after stale check: {joined}")

    result = user_batch.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=NOW, run=fake_run)
    assert result is None
    assert state.active_batch is None
    assert [entry.branch for entry in state.dock] == ["feat/a"]


def test_already_merged_orphan_branch_is_skipped_silently(tmp_path: Path, capsys) -> None:
    state = user_batch.BatchState(user="alice", dock=[_entry("feat/a", 5)])

    def fake_run(cmd: Sequence[str], _cwd: Path | None) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "deadbeef\trefs/heads/batch/alice-merged\n", ""
        if "fetch" in joined:
            return 0, "", ""
        if "log --format=%s origin/main..origin/batch/alice-merged" in joined:
            return 0, "", ""
        raise AssertionError(f"unexpected command for merged branch: {joined}")

    result = user_batch.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=NOW, run=fake_run)
    assert result is None
    assert "Skipping stale orphan batch branch" not in capsys.readouterr().err


def test_fresh_orphan_branch_is_adopted(tmp_path: Path) -> None:
    fresh_ts = int((NOW - timedelta(seconds=60)).timestamp())
    member_full = "abc1234" + "0" * 33
    state = user_batch.BatchState(user="alice", dock=[_entry("feat/a", 5), _entry("feat/b", 3)])

    def fake_run(cmd: Sequence[str], _cwd: Path | None) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "deadbeef\trefs/heads/batch/alice-fresh\n", ""
        if "fetch" in joined:
            return 0, "", ""
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, member_full + "\n", ""
        if "log -1 --format=%ct" in joined:
            return 0, f"{fresh_ts}\n", ""
        if "log --format=%s origin/main..origin/batch/alice-fresh" in joined:
            return 0, "chore(batch): merge feat/a (abc1234)\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            if head == "feat/a":
                return 0, json.dumps([{"number": 203, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": member_full, "labels": [], "comments": [], "reviewDecision": "", "statusCheckRollup": [{"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"}, {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"}]}]), ""
            return 0, json.dumps({"number": 202, "url": "https://example.invalid/pull/202", "state": "OPEN"}), ""
        if "gh pr edit" in joined:
            return 0, "", ""
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, "alice/repo\n", ""
        raise AssertionError(f"unexpected command: {joined}")

    result = user_batch.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=NOW, run=fake_run)
    assert result is not None
    assert result["pr_number"] == 202
    assert state.active_batch is not None
    assert state.active_batch.branch == "batch/alice-fresh"
    assert [entry.branch for entry in state.dock] == ["feat/b"]


# Note: stage classification is modeled abstractly in the TLA+ spec; user_batch formal tests follow.


def _active(opened_age_minutes: float) -> user_batch.ActiveBatch:
    return user_batch.ActiveBatch(
        branch="batch/alice-x",
        pr_number=201,
        pr_url="https://example.invalid/pull/201",
        opened_at=(NOW - timedelta(minutes=opened_age_minutes)).isoformat(),
    )


def test_active_batch_holds_dock_soon_after_batch_pr_opens() -> None:
    state = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        active_batch=_active(user_batch.JOIN_GRACE_MINUTES - 1),
        dock=[_entry("feat/a", 1440)],
    )
    decision = user_batch.evaluate_rule_b(state, now=NOW, force=False)
    assert decision.should_sail is False
    assert "wait on dock" in decision.reason
    assert decision.join_active is False


def test_active_batch_keeps_docked_branches_queued_after_grace_elapses() -> None:
    state = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        active_batch=_active(user_batch.JOIN_GRACE_MINUTES + 1),
        dock=[_entry("feat/a", 1440)],
    )
    decision = user_batch.evaluate_rule_b(state, now=NOW, force=False)
    assert decision.should_sail is False
    assert decision.join_active is False
    assert "wait on dock" in decision.reason
    forced = user_batch.evaluate_rule_b(state, now=NOW, force=True)
    assert forced.should_sail is False
    assert forced.join_active is False


def test_active_batch_with_last_join_at_still_holds_dock() -> None:
    state = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        active_batch=user_batch.ActiveBatch(
            branch="batch/alice-x",
            pr_number=201,
            pr_url="https://example.invalid/pull/201",
            opened_at=(NOW - timedelta(hours=2)).isoformat(),
            last_join_at=(NOW - timedelta(minutes=user_batch.JOIN_GRACE_MINUTES - 1)).isoformat(),
        ),
        dock=[_entry("feat/a", 1440)],
    )
    decision = user_batch.evaluate_rule_b(state, now=NOW, force=False)
    assert decision.should_sail is False
    assert decision.join_active is False


def test_window_counts_from_last_landing_when_no_active_batch() -> None:
    landed = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        last_landed_at=(NOW - timedelta(minutes=5)).isoformat(),
        dock=[_entry("feat/a", 1440)],
    )
    decision = user_batch.evaluate_rule_b(landed, now=NOW, force=False)
    assert decision.should_sail is False

    elapsed = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        last_landed_at=(NOW - timedelta(minutes=31)).isoformat(),
        dock=[_entry("feat/a", 1440)],
    )
    decision = user_batch.evaluate_rule_b(elapsed, now=NOW, force=False)
    assert decision.should_sail is True
    assert "window elapsed" in decision.reason


def test_threshold_grace_still_holds_full_dock_with_open_batch() -> None:
    state = user_batch.BatchState(
        user="alice",
        max_branches=2,
        window_minutes=30,
        active_batch=_active(0.5),
        dock=[_entry("feat/a", 1440), _entry("feat/b", 0.1)],
    )
    decision = user_batch.evaluate_rule_b(state, now=NOW, force=False)
    assert decision.should_sail is False
