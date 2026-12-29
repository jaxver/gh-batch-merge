"""Tests for unified CI review-loop, heavy-admission, and auto-merge controller."""

from __future__ import annotations

import json

from gh_batch_merge import repair_admission
from gh_batch_merge import review_admission_controller as ctrl


def test_at_most_one_live_review_lap() -> None:
    assert ctrl.can_dispatch_review_lap(active_review_live=False, same_head=True) is True
    assert ctrl.can_dispatch_review_lap(active_review_live=True, same_head=True) is False
    assert ctrl.can_dispatch_review_lap(active_review_live=False, same_head=False) is False


def test_heavy_release_requires_green_tier0_and_no_live_review() -> None:
    assert ctrl.can_release_heavy(tier0_verdict="green", active_review_live=False, same_head=True) is True
    assert ctrl.can_release_heavy(tier0_verdict="red", active_review_live=False, same_head=True) is False
    assert ctrl.can_release_heavy(tier0_verdict="pending", active_review_live=False, same_head=True) is False
    assert ctrl.can_release_heavy(tier0_verdict="green", active_review_live=True, same_head=True) is False
    assert ctrl.can_release_heavy(tier0_verdict="green", active_review_live=False, same_head=False) is False


def test_merge_never_commits_stale_head() -> None:
    assert ctrl.can_merge_head(verified_head="aaa", live_head="aaa", heavy_released=True, checks_green=True) is True
    assert ctrl.can_merge_head(verified_head="aaa", live_head="bbb", heavy_released=True, checks_green=True) is False
    assert ctrl.can_merge_head(verified_head="", live_head="aaa", heavy_released=True, checks_green=True) is False
    assert ctrl.can_merge_head(verified_head="aaa", live_head="aaa", heavy_released=False, checks_green=True) is False
    assert ctrl.can_merge_head(verified_head="aaa", live_head="aaa", heavy_released=True, checks_green=False) is False


def test_repair_cap_enforced() -> None:
    decision = repair_admission.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="success",
        ocr_reread_state=None,
        findings={"ocr": True},
        repair_laps=repair_admission.MAX_REPAIR_LAPS,
        unconsumed_ocr_findings=True,
    )
    assert decision.action == "capped"
    assert ctrl.evaluate_repair_gate(True, decision.action) is False
    assert ctrl.evaluate_repair_gate(True, "run-agent") is True
    assert ctrl.evaluate_repair_gate(False, "run-agent") is False


def test_failed_job_never_closes_lap_success() -> None:
    assert ctrl.close_lap_conclusion(["success", "success", "skipped", "success"]) == "success"
    assert ctrl.close_lap_conclusion(["success", "failure", "success", "success"]) == "failure"
    assert ctrl.close_lap_conclusion(["success", "cancelled", "success", "success"]) == "failure"


def test_resolve_repair_outcome_and_status_payload() -> None:
    assert (
        ctrl.resolve_repair_outcome(
            admission_outcome="",
            bounded_result="success",
            gate_blocked=False,
            push_outcome="success",
            pushed_head="bbb",
            expected_head="aaa",
            tier0_blocked=False,
            rate_limited=True,
        )
        == "rate-limited"
    )
    assert (
        ctrl.resolve_repair_outcome(
            admission_outcome="",
            bounded_result="success",
            gate_blocked=True,
            push_outcome="",
            pushed_head="",
            expected_head="aaa",
            tier0_blocked=False,
            rate_limited=False,
        )
        == "gate-blocked"
    )
    assert (
        ctrl.resolve_repair_outcome(
            admission_outcome="",
            bounded_result="success",
            gate_blocked=False,
            push_outcome="success",
            pushed_head="bbb",
            expected_head="aaa",
            tier0_blocked=False,
            rate_limited=False,
        )
        == "pushed"
    )
    assert ctrl.repair_status_payload("gate-blocked") == ("failure", "Repair blocked by pre-push gate (not committed)")
    assert ctrl.repair_status_payload("rate-limited") == ("failure", "Repair push rate-limited; retry pending")
    assert ctrl.repair_status_payload("pushed")[0] == "success"


def test_cli_subcommands(monkeypatch, tmp_path, capsys) -> None:
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert ctrl.main(["repair-gate", "--head-gate", "true", "--admission-action", "run-agent"]) == 0
    assert "should_run=true\n" in out_file.read_text(encoding="utf-8")

    assert ctrl.main(["repair-status", "--outcome", "pushed"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "success"

    assert ctrl.main(["close-lap", "--results", "success", "failure", "success"]) == 0
    assert capsys.readouterr().out.strip() == "failure"
