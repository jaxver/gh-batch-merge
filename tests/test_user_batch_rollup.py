"""Admission rollup treats the newest check-run per name as the verdict."""

from __future__ import annotations

from typing import Any

from gh_batch_merge import user_batch as ub


def _pr(rollup: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "number": 2562,
        "headRefName": "chore/use-standalone-test-smells",
        "headRefOid": "5" * 40,
        "title": "chore: x",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": rollup,
    }


def _review(conclusion: str, completed_at: str) -> dict[str, Any]:
    return {
        "name": "review",
        "workflowName": "OCR Code Review",
        "status": "COMPLETED",
        "conclusion": conclusion,
        "completedAt": completed_at,
    }


def test_superseded_failure_does_not_block_admission() -> None:
    pr = _pr(
        [
            _review("FAILURE", "2026-12-06T13:12:48Z"),
            _review("SUCCESS", "2026-12-07T09:30:00Z"),
            {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
    )
    assert ub._pr_admission_blockers(pr, tracked_branches=set()) is None


def test_superseded_success_does_not_mask_latest_failure() -> None:
    pr = _pr(
        [
            _review("SUCCESS", "2026-12-07T09:30:00Z"),
            _review("FAILURE", "2026-12-07T10:12:48Z"),
            {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
    )
    assert ub._pr_admission_blockers(pr, tracked_branches=set()) == "check failed: review (FAILURE)"


def test_untimestamped_entries_keep_any_failure_semantics() -> None:
    pr = _pr(
        [
            {"name": "review", "workflowName": "OCR Code Review", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "review", "workflowName": "OCR Code Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
    )
    assert ub._pr_admission_blockers(pr, tracked_branches=set()) == "check failed: review (FAILURE)"
