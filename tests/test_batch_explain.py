from __future__ import annotations

import json
from pathlib import Path

from gh_batch_merge import batch_explain, user_batch


def test_explain_pr_reports_admission_blocker(tmp_path: Path) -> None:
    head = "a" * 40
    pr = {
        "number": 3000,
        "headRefName": "fix/x",
        "baseRefName": "main",
        "headRefOid": head,
        "isDraft": False,
        "labels": [],
        "body": "",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"name": "check", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "Validation Gates"}],
        "comments": [
            {"author": {"login": "github-actions[bot]"}, "body": '<!-- ocr-review-state {"last_reviewed_head":"' + head + '"} ocr-review-state -->'},
            {"author": {"login": "github-actions[bot]"}, "body": "<!-- ocr-summary --> OpenCodeReview** found **2** issue(s) in this PR."},
        ],
    }

    def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps(pr), ""
        return 1, "", "unexpected"

    result = batch_explain.explain_pr(pr, None, run, tmp_path)
    assert result["admission_blocker"] == "ocr findings awaiting repair (2)"
    assert result["eligible"] is False
    assert result["reason"] == "ocr findings awaiting repair (2)"


def test_explain_dock_reports_conflict_blocking_sail(tmp_path: Path) -> None:
    state = user_batch.BatchState(
        user="u",
        base="main",
        dock=[user_batch.DockEntry(branch="b1", sha="1" * 40, title="x", enqueued_at="2020-01-01T00:00:00+00:00")],
    )

    def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        if cmd[:5] == ["git", "-C", str(tmp_path), "fetch"]:
            return 0, "", ""
        if cmd[:5] == ["git", "-C", str(tmp_path), "merge-tree"]:
            return 1, "CONFLICT file.py", ""
        if cmd[:5] == ["git", "-C", str(tmp_path), "rev-parse"]:
            return 0, "1" * 40 + "\n", ""
        return 1, "", "unexpected"

    result = batch_explain.explain_dock(tmp_path, state, run)
    assert result["decision"]["should_sail"] is True
    assert result["dock"][0]["merge_vs_base"]["state"] == "conflict"
    assert result["sail_blocked"] is True
    assert "no docked branch merges cleanly" in result["sail_reason"]


def test_explain_dock_omits_a_docked_branch_whose_pr_already_merged(tmp_path: Path) -> None:
    state = user_batch.BatchState(
        user="u",
        base="main",
        dock=[user_batch.DockEntry(branch="b1", sha="1" * 40, title="x", enqueued_at="2020-01-01T00:00:00+00:00")],
    )

    def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            return 0, json.dumps([{"number": 9, "state": "MERGED"}]), ""
        return 1, "", "unexpected"

    result = batch_explain.explain_dock(tmp_path, state, run)
    assert result["dock"] == []
    assert state.dock == []
    assert result["sail_reason"] == "dock is empty"
