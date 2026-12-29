from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from gh_batch_merge import _tier0 as tier0
from gh_batch_merge import repair_admission as ra

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "src" / "gh_batch_merge" / "repair_admission.py"

NO_FINDINGS = {"ocr": False, "style-review": False, "deep-review": False}
OCR_FINDING = {"ocr": True, "style-review": False, "deep-review": False}


CHECK_OWNER = {
    "Focused PR validation": "validation-gates.yml",
    "python-test": "python-test.yml",
}


def _owner(name: str) -> str:
    return CHECK_OWNER.get(name, "ci.yml")


def _ids(names: list[str]) -> list[dict[str, str]]:
    return [{"workflow": _owner(name), "name": name} for name in names]


def _owned(name: str, conclusion: str) -> dict[str, object]:
    return {
        "name": name,
        "conclusion": conclusion,
        "status": "completed",
        "workflow": _owner(name),
        "event": "pull_request",
        "head_sha": "a" * 40,
        "run_id": 1,
        "run_attempt": 1,
        "id": 1,
        "pull_requests": [7],
    }


def _decide(**overrides):
    kwargs = {
        "is_pr_head": True,
        "tier0_state": "green",
        "ocr_run_state": "none",
        "ocr_reread_state": None,
        "findings": NO_FINDINGS,
    }
    kwargs.update(overrides)
    return ra.decide(**kwargs)


@pytest.mark.parametrize(
    ("label", "kwargs", "expected_action", "expected_ocr_input", "expected_tier0_input"),
    [
        ("step1 not head stops", {"is_pr_head": False}, "stop", "", ""),
        ("step1 not head stops even when red", {"is_pr_head": False, "tier0_state": "red"}, "stop", "", ""),
        ("step2 indeterminate holds", {"tier0_state": "indeterminate"}, "hold", "", ""),
        ("step2 blocked holds", {"tier0_state": "blocked"}, "hold", "", ""),
        ("step2 red runs agent with diagnostics", {"tier0_state": "red", "ocr_run_state": "success", "findings": OCR_FINDING}, "run-agent", "used", "used"),
        ("step2 red defers to pending OCR (one pass with both inputs)", {"tier0_state": "red", "ocr_run_state": "in_progress"}, "await-ocr", "", ""),
        ("step2 red with no OCR run runs agent on diagnostics", {"tier0_state": "red", "ocr_run_state": "none"}, "run-agent", "none", "used"),
        ("step2 red with failed OCR runs agent on diagnostics", {"tier0_state": "red", "ocr_run_state": "failure"}, "run-agent", "failed", "used"),
        ("step2 red with clean OCR runs agent on diagnostics", {"tier0_state": "red", "ocr_run_state": "success", "findings": NO_FINDINGS}, "run-agent", "used", "used"),
        ("3a no OCR run continues without OCR input", {"ocr_run_state": "none"}, "run-agent", "none", ""),
        ("3b success with findings runs agent with OCR input", {"ocr_run_state": "success", "findings": OCR_FINDING}, "run-agent", "used", ""),
        ("3b success with only ocr finding", {"ocr_run_state": "success", "findings": {"ocr": True, "style-review": False, "deep-review": False}}, "run-agent", "used", ""),
        ("3b success with only style-review finding", {"ocr_run_state": "success", "findings": {"ocr": False, "style-review": True, "deep-review": False}}, "run-agent", "used", ""),
        ("3b success with only deep-review finding", {"ocr_run_state": "success", "findings": {"ocr": False, "style-review": False, "deep-review": True}}, "run-agent", "used", ""),
        ("3b success and no findings is clean", {"ocr_run_state": "success", "findings": NO_FINDINGS}, "clean", "used", ""),
        ("3c failure continues with ocr failed", {"ocr_run_state": "failure", "findings": OCR_FINDING}, "run-agent", "failed", ""),
        ("3c cancelled continues with ocr cancelled", {"ocr_run_state": "cancelled", "findings": NO_FINDINGS}, "run-agent", "cancelled", ""),
        ("3d queued first read defers for re-read", {"ocr_run_state": "queued"}, "await-ocr", "", ""),
        ("3d in_progress first read defers for re-read", {"ocr_run_state": "in_progress"}, "await-ocr", "", ""),
        ("race: re-read success with findings runs agent", {"ocr_run_state": "in_progress", "ocr_reread_state": "success", "findings": OCR_FINDING}, "run-agent", "used", ""),
        ("race: red head with re-read success runs agent with both inputs", {"tier0_state": "red", "ocr_run_state": "in_progress", "ocr_reread_state": "success", "findings": OCR_FINDING}, "run-agent", "used", "used"),
        ("race: re-read success clean", {"ocr_run_state": "queued", "ocr_reread_state": "success", "findings": NO_FINDINGS}, "clean", "used", ""),
        ("race: re-read failure continues", {"ocr_run_state": "in_progress", "ocr_reread_state": "failure"}, "run-agent", "failed", ""),
        ("race: re-read cancelled continues", {"ocr_run_state": "queued", "ocr_reread_state": "cancelled"}, "run-agent", "cancelled", ""),
        ("race: re-read none continues without OCR input", {"ocr_run_state": "queued", "ocr_reread_state": "none"}, "run-agent", "none", ""),
        ("race: re-read still in progress defers", {"ocr_run_state": "in_progress", "ocr_reread_state": "in_progress"}, "deferred", "", ""),
        ("race: re-read still queued defers", {"ocr_run_state": "queued", "ocr_reread_state": "queued"}, "deferred", "", ""),
    ],
)
def test_decision_tree_branches(label, kwargs, expected_action, expected_ocr_input, expected_tier0_input):
    decision = _decide(**kwargs)
    assert (decision.action, decision.ocr_input, decision.tier0_input) == (expected_action, expected_ocr_input, expected_tier0_input), label


def test_missing_or_failed_ocr_run_routes_to_agent_even_without_findings():
    """Findings only shape the OCR input handed to the agent, never the routing: without a
    successful OCR run the agent runs (and 'clean' is unreachable — it needs step 3b)."""
    for state in ("none", "failure", "cancelled"):
        decision = _decide(ocr_run_state=state, findings=NO_FINDINGS)
        assert decision.action == "run-agent", state


def test_reread_overrides_pending_first_read():
    assert _decide(ocr_run_state="queued", ocr_reread_state="success", findings=NO_FINDINGS).action == "clean"


@pytest.mark.parametrize(("field", "value"), [
    ("tier0_state", "maybe"),
    ("ocr_run_state", "unknown"),
    ("ocr_reread_state", "bogus"),
])
def test_invalid_states_raise(field, value):
    with pytest.raises(ValueError, match=f"^unknown {field}: '{value}'$"):
        _decide(**{field: value})


@pytest.mark.parametrize(
    ("name", "conclusion", "expected_state"),
    [
        ("lint", "failure", "red"),
        ("python-test", "timed_out", "red"),
        ("python-test", "success", "green"),
        ("python-test", "cancelled", "indeterminate"),
        ("Focused heavy validation", "failure", "green"),
        ("integration-tests", "failure", "green"),
        ("Focused PR validation", "failure", "red"),
        ("Focused aggregate", "failure", "green"),
        ("Heavy dispatch aggregate", "failure", "green"),
        ("repair", "failure", "green"),
        ("review", "failure", "green"),
        ("code-review / review", "failure", "green"),
        ("code-review / preflight / scheduling gate", "failure", "green"),
        ("preflight / scheduling gate", "failure", "green"),
        ("review", "failure", "green"),
        ("update_state", "failure", "green"),
        ("preflight", "failure", "green"),
    ],
)
def test_check_run_classification(name, conclusion, expected_state):
    expected = [name] if tier0.is_tier0(name) else ["lint"]
    runs = [_owned(name, conclusion)] + ([] if name == "lint" else [_owned("lint", "success")])
    verdict = tier0.resolve_verdict(evaluated_sha="a" * 40, expected=_ids(expected), check_runs=runs)
    assert verdict.state == expected_state, name


def test_verdict_empty_and_mixed():
    verdict = tier0.resolve_verdict(evaluated_sha="a" * 40, expected=_ids(["lint"]), check_runs=[])
    assert verdict.state == "indeterminate"
    runs = [_owned("integration-tests", "failure"), _owned("lint", "success"), _owned("python-test", "failure")]
    verdict = tier0.resolve_verdict(evaluated_sha="a" * 40, expected=_ids(["lint", "python-test"]), check_runs=runs)
    assert verdict.state == "red"
    assert [ref["name"] for ref in verdict.red] == ["python-test"]


@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        ("pushed", "success"),
        ("clean", "success"),
        ("no-op", "success"),
        ("hold", "held:tier0"),
        ("capped", "held:cap"),
        ("skipped-red", "skipped:tier0-red"),
        ("failed", "failure"),
        ("refused", "refused:push"),
        ("rate-limited", "refused:rate-limit"),
    ],
)
def test_outcome_to_state(outcome, state):
    assert ra.outcome_to_state(outcome) == state


def test_empty_outcome_has_no_mapping():
    assert ra.outcome_to_state("") is None


def test_unknown_outcome_raises():
    with pytest.raises(ValueError, match="^unknown outcome: 'bogus'$"):
        ra.outcome_to_state("bogus")


def _run_cli(*args, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )


def test_cli_decide_round_trip():
    payload = {
        "is_pr_head": True,
        "tier0_state": "green",
        "ocr_run_state": "success",
        "ocr_reread_state": None,
        "findings": NO_FINDINGS,
    }
    result = _run_cli("decide", stdin=json.dumps(payload))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"action": "clean", "ocr_input": "used", "tier0_input": ""}


def test_cli_decide_rejects_invalid_state():
    result = _run_cli("decide", stdin=json.dumps({"is_pr_head": True, "tier0_state": "maybe", "ocr_run_state": "none", "findings": NO_FINDINGS}))
    assert (result.returncode, result.stdout, result.stderr) == (
        2, "", "repair_admission: unknown tier0_state: 'maybe'\n"
    )




def test_cli_outcome_state():
    result = _run_cli("outcome-state", "deferred")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "deferred:ocr"

    capped = _run_cli("outcome-state", "capped")
    assert capped.returncode == 0, capped.stderr
    assert capped.stdout.strip() == "held:cap"

    gate_blocked = _run_cli("outcome-state", "gate-blocked")
    assert gate_blocked.returncode == 0, gate_blocked.stderr
    assert gate_blocked.stdout.strip() == "failure"


def test_cap_gates_only_agent_runs_and_a_clean_head_never_caps():
    """A head with nothing left to repair resolves clean at the lap cap; the cap only
    denies a further agent run (two no-op laps should not poison the counter for a clean head)."""
    stuck_clean = ra.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="success",
        ocr_reread_state=None,
        findings=NO_FINDINGS,
        repair_laps=ra.MAX_REPAIR_LAPS,
    )
    assert stuck_clean.action == "clean"
    assert stuck_clean.ocr_input == "used"

    still_capped = ra.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="failure",
        ocr_reread_state=None,
        findings=NO_FINDINGS,
        repair_laps=ra.MAX_REPAIR_LAPS,
    )
    assert still_capped.action == "capped"
    assert still_capped.ocr_input == "cap"


def test_lap_two_admitted_only_for_unconsumed_ocr_and_lap_three_denied():
    lap2_clean = ra.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="success",
        ocr_reread_state=None,
        findings={"ocr": True, "style-review": False, "deep-review": False},
        repair_laps=1,
        unconsumed_ocr_findings=False,
    )
    assert lap2_clean.action == "clean"

    lap2_unconsumed = ra.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="success",
        ocr_reread_state=None,
        findings={"ocr": True, "style-review": False, "deep-review": False},
        repair_laps=1,
        unconsumed_ocr_findings=True,
    )
    assert lap2_unconsumed.action == "run-agent"

    lap3_cap = ra.decide(
        is_pr_head=True,
        tier0_state="green",
        ocr_run_state="success",
        ocr_reread_state=None,
        findings={"ocr": True, "style-review": False, "deep-review": False},
        repair_laps=2,
        unconsumed_ocr_findings=True,
    )
    assert lap3_cap.action == "capped"
    assert lap3_cap.ocr_input == "cap"

    cli_cap = _run_cli(
        "decide",
        stdin=json.dumps(
            {
                "is_pr_head": True,
                "tier0_state": "green",
                "ocr_run_state": "success",
                "ocr_reread_state": None,
                "findings": OCR_FINDING,
                "repair_laps": ra.MAX_REPAIR_LAPS,
                "unconsumed_ocr_findings": True,
            }
        ),
    )
    assert cli_cap.returncode == 0, cli_cap.stderr
    assert json.loads(cli_cap.stdout) == {"action": "capped", "ocr_input": "cap", "tier0_input": ""}
