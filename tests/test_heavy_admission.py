import json
import subprocess

import pytest

from gh_batch_merge import _gh_json
from gh_batch_merge import heavy_admission as ha
from gh_batch_merge.heavy_admission import (
    DEFERRAL_MARKER,
    PRE_EXISTING,
    REGRESSION,
    UNATTRIBUTED,
    Snapshot,
    classify_red_check,
    classify_tier0,
    decide_release,
    evaluate_pr,
    is_tier0,
    main,
)


@pytest.fixture(autouse=True)
def _allow_standalone_heavy_in_legacy_tests(monkeypatch):
    from gh_batch_merge import _scope

    monkeypatch.setenv("HEAVY_REQUIRE_BATCH", "off")
    monkeypatch.setattr(ha, "HEAVY_WORKFLOWS", {
        "validation-gates.yml": "Validation Gates",
        "perf-suite.yml": "Performance Suite",
    })
    monkeypatch.setattr(ha, "AGGREGATE_JOB_NAMES", {
        "validation-gates.yml": "Focused aggregate",
        "perf-suite.yml": "Extended validation aggregate",
    })
    monkeypatch.setattr(ha, "TIER1_JOB_NAMES", frozenset({
        "Focused heavy validation",
        "integration-tests",
    }))
    _scope.register_scope_selector(
        lambda files, pull_request: {
            "schema_version": 1,
            "required_children": [],
            "selected_gates": [],
            "candidate_suites": [],
            "jobs": {"python_test_suite": {"selected": False, "reason": "test"}},
            "flags": {"specification": False},
            "expected_always": [
                {"workflow": wf, "name": name} for wf, name in REQUIRED_IDENTITIES
            ],
        }
    )
    try:
        yield
    finally:
        _scope.register_scope_selector(None)

REPO = "o/r"
PR = 7
HEAD = "a1b2c3d" + "0" * 33
BASE = "e4f5a6b" + "0" * 33
OTHER = "9999999" + "0" * 33
LOOP = "PR Review Loop"
OCR = "Code Review"
VG = "Validation Gates"
UIQA = "UI Smoke Tests"
RESOURCE = "Performance Suite"
MAIN_SHA = "664abad" + "0" * 33


def check(name, conclusion="success", *, status="completed", run_id=None):
    url = f"https://github.com/o/r/actions/runs/{run_id}/job/1" if run_id else None
    return {"name": name, "status": status, "conclusion": conclusion, "details_url": url, "html_url": url or ""}


def wrun(run_id, workflow, *, event="pull_request", status="completed", conclusion="success",
         head=HEAD, title=None, attempt=1):
    if title is None:
        prefix = "heavy " if event == "workflow_dispatch" else ""
        title = f"{workflow} {prefix}PR#{PR} {head[:7]}"
    return {
        "databaseId": run_id,
        "workflowName": workflow,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "headSha": head,
        "displayTitle": title if title is not None else f"{workflow} PR#{PR} {head[:7]}",
        "attempt": attempt,
        "url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


def _null_runner(args):
    raise AssertionError(f"unexpected gh call in hold-path test: {args}")


def test_a_batched_member_is_not_admitted_to_heavy_validation():
    pr = {"number": PR, "headRefName": "feat/x", "headRefOid": HEAD, "labels": [{"name": "queue-batched"}]}
    result = ha.evaluate_pr(_null_runner, "o/r", pr, [])
    assert result["batched"] is True
    assert result["state"] is None and result["dispatch"] == [] and result["release"] is False


def snap(**overrides):
    base = dict(
        pr_number=PR,
        branch="feat/x",
        head_sha=HEAD,
        current_head_sha=HEAD,
        check_runs=[check("Lint"), check("Unit tests"), check("Focused heavy validation", None, status="queued")],
        runs=[wrun(10, VG)],
        comments=[],
        parent_check_runs=[],
        last_status=None,
    )
    base.update(overrides)
    return Snapshot(**base)


def repair_comments(base=BASE, head=HEAD):
    return [f"agent-pr-repair-meta\nbase_head={base}\nrepair_head={head}"]



@pytest.mark.parametrize(
    "name",
    [
        "Focused heavy validation",
        "integration-tests",
        "review",
        "repair",
        "update_state",
        "preflight",
        "code-review",
        "code-review / review",
        "heavy-admission",
    ],
)
def test_non_tier0_names(name):
    assert not is_tier0(check(name))


@pytest.mark.parametrize("name", ["Lint", "Unit tests", "Focused PR validation", "PR Preflight", "Validation Gates / lint"])
def test_tier0_names(name):
    assert is_tier0(check(name))


def test_heavy_tier_aggregates_are_not_tier0():
    assert not is_tier0(check("Focused aggregate"))
    assert not is_tier0(check("Heavy dispatch aggregate"))


@pytest.mark.parametrize("conclusion", ["success", "skipped", "neutral"])
def test_classify_green_for_ok_conclusions(conclusion):
    assert classify_tier0([check("Lint", conclusion)]) == {"state": "green", "red_checks": []}


def test_classify_empty_is_green():
    assert classify_tier0([]) == {"state": "green", "red_checks": []}


@pytest.mark.parametrize(
    "run",
    [check("Lint", None, status="in_progress"), check("Lint", None, status="queued"), check("Lint", None)],
)
def test_classify_running_when_unfinished(run):
    assert classify_tier0([run])["state"] == "running"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_classify_red_lists_names(conclusion):
    result = classify_tier0([check("Lint"), check("Unit tests", conclusion)])
    assert result == {"state": "red", "red_checks": ["Unit tests"]}


def test_classify_running_wins_over_red():
    result = classify_tier0([check("Lint", "failure"), check("Unit tests", None, status="in_progress")])
    assert result["state"] == "running"
    assert result["red_checks"] == ["Lint"]


def test_classify_ignores_tier1_red():
    assert classify_tier0([check("Focused heavy validation", "failure")])["state"] == "green"



@pytest.mark.parametrize(
    ("parent", "attempt", "expected"),
    [
        ("success", 1, (REGRESSION, ha.RERUN)),
        ("success", 2, (REGRESSION, ha.NO_RERUN)),
        ("success", None, (REGRESSION, ha.NO_RERUN)),
        ("failure", 1, (PRE_EXISTING, ha.NO_RERUN)),
        ("failure", 2, (PRE_EXISTING, ha.NO_RERUN)),
        ("cancelled", 1, (UNATTRIBUTED, ha.RERUN)),
        ("cancelled", 2, (UNATTRIBUTED, ha.NO_RERUN)),
        (None, 1, (UNATTRIBUTED, ha.RERUN)),
        (None, None, (UNATTRIBUTED, ha.NO_RERUN)),
    ],
)
def test_classify_red_check(parent, attempt, expected):
    assert classify_red_check(parent, attempt) == expected



def test_stale_head_is_no_action():
    decision = decide_release(_null_runner, REPO, snap(current_head_sha=OTHER))
    assert decision.state is None
    assert not decision.release and not decision.dispatch and not decision.self_heal_loop


def test_stale_head_ignores_release_override():
    decision = decide_release(_null_runner, REPO, snap(current_head_sha=OTHER), release_head=HEAD)
    assert decision.state is None and not decision.release


def test_tier0_running_holds():
    decision = decide_release(_null_runner, REPO, snap(check_runs=[check("Lint", None, status="in_progress")]))
    assert decision.state == "pending"
    assert decision.description == "held: tier 0 running"
    assert not decision.release


def test_head_with_no_tier0_check_runs_is_held_not_released():
    only_agentic = [check("code-review / check"), check("Focused heavy validation", None, status="queued")]
    for checks in ([], only_agentic):
        decision = decide_release(_null_runner, REPO, snap(check_runs=checks, runs=[]))
        assert decision.state == "pending"
        assert decision.description == "held: waiting for tier 0 to start"
        assert not decision.release and decision.dispatch == ()


def test_head_whose_only_tier0_runs_are_dispatch_runs_is_held_not_released():
    dispatch_checks = [check("Lint", run_id=20), check("Unit tests", run_id=20)]
    runs = [wrun(20, VG, event="workflow_dispatch")]
    decision = decide_release(_null_runner, REPO, snap(check_runs=dispatch_checks, runs=runs))
    assert decision.state == "pending"
    assert decision.description == "held: waiting for tier 0 to start"
    assert not decision.release and decision.dispatch == ()


def test_green_no_heavy_run_on_head_succeeds_without_dispatch():
    decision = decide_release(_null_runner, REPO, snap(runs=[]))
    assert decision.state == "success"
    assert decision.description == "no heavy workflow for this head"
    assert decision.release and decision.dispatch == ()


def test_green_dispatches_only_workflows_with_pull_request_run_on_head():
    runs = [wrun(10, VG), wrun(11, RESOURCE, head=OTHER)]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.release
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.state == "pending" and decision.description == "running"


def test_green_dispatches_all_heavy_workflows():
    runs = [wrun(10, VG), wrun(12, RESOURCE)]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ("validation-gates.yml", "perf-suite.yml")


def test_existing_non_cancelled_dispatch_is_not_redispatched():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", status="in_progress", conclusion=None)]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ()
    assert decision.state == "pending" and decision.description == "running"


def cancelled_lap_gh(jobs, *, run_id=20):
    return FakeGh(routes(run_attempts={run_id: 1}, jobs={(run_id, 1): jobs}))


def test_cancelled_dispatch_is_redispatched():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation", "cancelled")])
    assert decide_release(gh, REPO, snap(runs=runs)).dispatch == ("validation-gates.yml",)


def test_cancelled_dispatch_with_unknown_attempt_is_redispatched():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    assert decide_release(FakeGh(), REPO, snap(runs=runs)).dispatch == ("validation-gates.yml",)


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
def test_cancelled_dispatch_with_a_live_job_holds_without_a_successor(status):
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation", None, status=status)])
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.dispatch == ()
    assert decision.state == "pending" and decision.release
    assert decision.description == "held: cancelled heavy lap still running"


def test_cancelled_dispatch_with_a_green_aggregate_is_release_evidence():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([
        job("Focused heavy validation"),
        job(VG_AGGREGATE),
        job("Re-drive heavy admission for this PR head", "cancelled"),
    ])
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "success" and decision.description == "heavy validation passed"
    assert decision.release and decision.dispatch == ()


@pytest.mark.parametrize("heavy_conclusion", ["failure", "timed_out", "cancelled"])
def test_cancelled_dispatch_with_a_non_green_heavy_job_is_not_evidence(heavy_conclusion):
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation", heavy_conclusion), job(VG_AGGREGATE)])
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "pending" and decision.dispatch == ("validation-gates.yml",)


def test_older_passed_cancelled_lap_does_not_mask_a_newer_red_one():
    runs = [
        wrun(10, VG),
        wrun(20, VG, event="workflow_dispatch", conclusion="cancelled"),
        wrun(21, VG, event="workflow_dispatch", conclusion="cancelled"),
    ]
    gh = FakeGh(routes(
        run_attempts={20: 1, 21: 1},
        jobs={(20, 1): [job("Focused heavy validation"), job(VG_AGGREGATE)],
              (21, 1): [job("Focused heavy validation"), job(VG_AGGREGATE, "failure")]},
    ))
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "pending" and decision.dispatch == ("validation-gates.yml",)

def test_cancelled_dispatch_with_a_red_aggregate_is_not_evidence():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation"), job(VG_AGGREGATE, "failure")])
    assert decide_release(gh, REPO, snap(runs=runs)).dispatch == ("validation-gates.yml",)


def test_live_cancelled_lap_does_not_block_dispatching_another_heavy_workflow():
    runs = [wrun(10, VG), wrun(12, RESOURCE), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation", None, status="in_progress")])
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.dispatch == ("perf-suite.yml",)
    assert decision.state == "pending" and decision.description == "running"


def test_green_cancelled_lap_does_not_hide_another_missing_heavy_workflow():
    runs = [wrun(10, VG), wrun(12, RESOURCE), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = cancelled_lap_gh([job("Focused heavy validation"), job(VG_AGGREGATE)])
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.dispatch == ("perf-suite.yml",)
    assert decision.state == "pending"


def test_green_cancelled_lap_plus_green_second_workflow_releases():
    runs = [
        wrun(10, VG), wrun(12, RESOURCE),
        wrun(20, VG, event="workflow_dispatch", conclusion="cancelled"),
        wrun(30, RESOURCE, event="workflow_dispatch"),
    ]
    gh = FakeGh(routes(
        run_attempts={20: 1, 30: 1},
        jobs={(20, 1): [job("Focused heavy validation"), job(VG_AGGREGATE)],
              (30, 1): [job(HEAVY_AGGREGATE, run_id=30)]},
    ))
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "success" and decision.release and decision.dispatch == ()


def test_live_non_cancelled_dispatch_blocks_a_successor_even_beside_a_cancelled_lap():
    runs = [
        wrun(10, VG),
        wrun(20, VG, event="workflow_dispatch", conclusion="cancelled"),
        wrun(21, VG, event="workflow_dispatch", status="in_progress", conclusion=None),
    ]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ()
    assert decision.state == "pending" and decision.description == "running"


def test_cancelled_lap_jobs_read_failure_fails_closed_without_dispatching():
    class JobsUnavailable(FakeGh):
        def __call__(self, args):
            args = list(args)
            if args[:2] == ["api", "--paginate"] and "/attempts/" in args[-1]:
                self.calls.append(args)
                raise ha.GhError("jobs api down")
            return super().__call__(args)

    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="cancelled")]
    gh = JobsUnavailable(boundary_routes(all_green_checks(), run_attempts={20: 1}))
    with pytest.raises(ha.GhError, match="jobs api down"):
        evaluate_pr(gh, REPO, PR_JSON, runs)
    assert gh.mutations() == []


def test_dispatch_for_other_head_does_not_count():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", head=OTHER)]
    assert decide_release(_null_runner, REPO, snap(runs=runs)).dispatch == ("validation-gates.yml",)


def test_main_ref_dispatch_titled_for_this_head_satisfies_heavy_evidence():
    """Heavy laps dispatch on the default branch: workflow_dispatch runs
    record the ref's head SHA (main), never the PR head. The title's 'heavy PR#<n> <sha>'
    is the authoritative head binding; requiring run headSha == PR head makes every main-ref
    dispatch invisible and re-dispatches forever."""
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", head=MAIN_SHA,
                                title=f"{VG} heavy PR#{PR} {HEAD[:7]}")]
    gh = FakeGh(routes(run_attempts={20: 1}, jobs={(20, 1): [job(VG_AGGREGATE)]}))
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "success" and decision.description == "heavy validation passed"
    assert decision.dispatch == () and decision.release


def test_main_ref_dispatch_titled_for_other_pr_does_not_satisfy_heavy_evidence():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", head=MAIN_SHA,
                                title=f"{VG} heavy PR#99 {HEAD[:7]}")]
    assert decide_release(_null_runner, REPO, snap(runs=runs)).dispatch == ("validation-gates.yml",)



def test_all_dispatches_completed_success():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch")]
    gh = FakeGh(routes(run_attempts={20: 1}, jobs={(20, 1): [job(VG_AGGREGATE)]}))
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "success" and decision.description == "heavy validation passed"
    assert decision.dispatch == () and decision.release


VG_AGGREGATE = "Focused aggregate"
HEAVY_AGGREGATE = "Extended validation aggregate"
HELD_AGGREGATE = "held: heavy aggregate not conclusive"


def job(name, conclusion="success", *, run_id=20, attempt=1, status="completed"):
    return {"name": name, "run_id": run_id, "run_attempt": attempt, "status": status, "conclusion": conclusion}


@pytest.mark.parametrize(
    ("workflow", "aggregate"),
    [(VG, VG_AGGREGATE), (UIQA, HEAVY_AGGREGATE), (RESOURCE, HEAVY_AGGREGATE)],
)
def test_valid_aggregate_on_current_attempt_releases_each_heavy_workflow(workflow, aggregate):
    gh = FakeGh(routes(run_attempts={20: 1}, jobs={(20, 1): [job(aggregate)]}))
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, workflow), wrun(20, workflow, event="workflow_dispatch")]))
    assert decision.state == "success" and decision.release


@pytest.mark.parametrize(
    ("run_attempts", "jobs"),
    [
        pytest.param({20: 1}, {(20, 1): [job("Lint")]}, id="missing"),
        pytest.param({20: 1}, {(20, 1): [job(VG_AGGREGATE, "skipped")]}, id="skipped"),
        pytest.param({20: 1}, {(20, 1): [job(VG_AGGREGATE, None, status="in_progress")]}, id="unfinished"),
        pytest.param({20: 1}, {(20, 1): [job(VG_AGGREGATE), job(VG_AGGREGATE)]}, id="duplicate"),
        pytest.param({20: 2}, {(20, 2): [job(VG_AGGREGATE, attempt=1)]}, id="old-attempt"),
        pytest.param({20: 1}, {(20, 1): [job(VG_AGGREGATE, run_id=21)]}, id="wrong-run"),
        pytest.param({}, {}, id="unknown-attempt"),
    ],
)
def test_missing_skipped_or_stale_aggregate_holds_green(run_attempts, jobs):
    gh = FakeGh(routes(run_attempts=run_attempts, jobs=jobs))
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, VG), wrun(20, VG, event="workflow_dispatch")]))
    assert decision.state == "pending"
    assert decision.description == HELD_AGGREGATE


def test_failed_aggregate_is_red():
    gh = FakeGh(routes(run_attempts={20: 1}, jobs={(20, 1): [job(VG_AGGREGATE, "failure")]}))
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, VG), wrun(20, VG, event="workflow_dispatch")]))
    assert decision.state == "failure"
    assert decision.description == "heavy validation failed: validation-gates.yml"


def test_dispatch_titled_for_other_pr_does_not_satisfy_heavy_evidence():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", title=f"{VG} heavy PR#99 {HEAD[:7]}")]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ("validation-gates.yml",)


def test_dispatch_titled_for_other_head_does_not_satisfy_heavy_evidence():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", title=f"{VG} heavy PR#{PR} {OTHER[:7]}")]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ("validation-gates.yml",)


def test_pull_request_run_for_other_pr_number_is_not_heavy():
    decision = decide_release(_null_runner, REPO, snap(runs=[wrun(10, VG, title=f"{VG} PR#99 {HEAD[:7]}")]))
    assert decision.state == "success" and decision.description == "no heavy workflow for this head"


def test_aggregate_api_error_fails_closed_without_posting_status():
    class JobsUnavailable(FakeGh):
        def __call__(self, args):
            args = list(args)
            if args[:2] == ["api", "--paginate"] and "/attempts/" in args[-1]:
                self.calls.append(args)
                raise ha.GhError("jobs api down")
            return super().__call__(args)

    gh = JobsUnavailable(boundary_routes(all_green_checks(), run_attempts={20: 1}))
    with pytest.raises(ha.GhError, match="jobs api down"):
        evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG), wrun(20, VG, event="workflow_dispatch")])
    assert not any("statuses" in " ".join(c) for c in gh.mutations())


def test_manual_dispatch_without_heavy_run_name_does_not_count():
    manual = wrun(20, VG, event="workflow_dispatch", title=f"{VG} PR#{PR} {HEAD[:7]}")
    decision = decide_release(_null_runner, REPO, snap(runs=[wrun(10, VG), manual]))
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.state == "pending" and decision.description == "running"


def test_dispatch_in_progress_is_running():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", status="in_progress", conclusion=None)]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.state == "pending" and decision.description == "running"


def test_dispatch_failure_is_failure():
    gh = FakeGh({f"api repos/{REPO}/git/ref/heads/main": json.dumps({"object": {"sha": HEAD}})})
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="failure")]
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "failure"
    assert decision.description == "heavy validation failed: validation-gates.yml"


def test_later_deduped_success_does_not_supersede_failed_execution():
    gh = FakeGh({f"api repos/{REPO}/git/ref/heads/main": json.dumps({"object": {"sha": HEAD}})})
    runs = [
        wrun(10, VG),
        wrun(20, VG, event="workflow_dispatch", conclusion="failure"),
        wrun(21, VG, event="workflow_dispatch", conclusion="success"),
    ]
    decision = decide_release(gh, REPO, snap(runs=runs))
    assert decision.state == "failure"
    assert decision.description == "heavy validation failed: validation-gates.yml"


def test_failed_dispatch_on_stale_main_redispatches_instead_of_latching_failure():
    """A heavy dispatch executes main; its headSha records the main SHA it ran. When that SHA
    is older than main's current tip, the failure says nothing about current main, so the
    admission must re-drive the workflow instead of latching failure."""
    stale_main = "fddafd593" + "0" * 25
    stale = wrun(20, VG, event="workflow_dispatch", conclusion="failure")
    stale["headSha"] = stale_main
    gh = FakeGh({f"api repos/{REPO}/git/ref/heads/main": json.dumps({"object": {"sha": MAIN_SHA}})})
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, VG), stale]))
    assert decision.state == "pending"
    assert decision.description == "running"
    assert decision.dispatch == ("validation-gates.yml",)


def test_failed_dispatch_on_current_main_still_latches_failure():
    """A real red on current main must stay a failure: re-driving would spin."""
    fresh = wrun(20, VG, event="workflow_dispatch", conclusion="failure")
    fresh["headSha"] = MAIN_SHA
    gh = FakeGh({f"api repos/{REPO}/git/ref/heads/main": json.dumps({"object": {"sha": MAIN_SHA}})})
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, VG), fresh]))
    assert decision.state == "failure"
    assert decision.description == "heavy validation failed: validation-gates.yml"


def test_redispatched_success_on_current_main_supersedes_stale_failure():
    """After the re-drive, the lowest-id on-tip dispatch is the authoritative verdict; the
    stale red on older main must not keep the head red."""
    stale_main = "fddafd593" + "0" * 25
    stale = wrun(20, VG, event="workflow_dispatch", conclusion="failure")
    stale["headSha"] = stale_main
    fresh = wrun(30, VG, event="workflow_dispatch", conclusion="success")
    fresh["headSha"] = MAIN_SHA
    gh = FakeGh({
        f"api repos/{REPO}/git/ref/heads/main": json.dumps({"object": {"sha": MAIN_SHA}}),
        **routes(run_attempts={30: 1}, jobs={(30, 1): [job(VG_AGGREGATE, run_id=30)]}),
    })
    decision = decide_release(gh, REPO, snap(runs=[wrun(10, VG), stale, fresh]))
    assert decision.state == "success" and decision.release


def test_skipped_heavy_dispatch_holds_instead_of_releasing_green():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch", conclusion="skipped")]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.description == "held: heavy evidence not conclusive"
    assert decision.state == "pending"
    assert decision.dispatch == ()


def test_one_dispatch_missing_dispatches_only_that_one():
    runs = [wrun(10, VG), wrun(12, RESOURCE), wrun(20, VG, event="workflow_dispatch")]
    decision = decide_release(_null_runner, REPO, snap(runs=runs))
    assert decision.dispatch == ("perf-suite.yml",)


_CONDITION2_ROWS = [
    (wrun(20, LOOP, status="in_progress", title=f"{LOOP} PR#{PR} {HEAD[:7]}"), True),
    (wrun(20, LOOP, status="queued", title=f"{LOOP} PR#{PR} {HEAD[:7]}"), True),
    (wrun(20, LOOP, status="in_progress", title=f"{LOOP} PR#{PR} {OTHER[:7]}"), False),
    (wrun(20, LOOP, status="in_progress", title=f"{LOOP} PR#99 {HEAD[:7]}"), False),
    (wrun(20, LOOP, status="completed", title=f"{LOOP} PR#{PR} {HEAD[:7]}"), False),
    (wrun(20, OCR, status="in_progress", title=f"{OCR} PR#{PR}"), True),
    (wrun(20, OCR, status="queued", title=f"{OCR} PR#99"), False),
    (wrun(20, "Some other workflow", status="in_progress", title=f"x PR#{PR}"), False),
]


@pytest.mark.parametrize("review_run", [run for run, blocks in _CONDITION2_ROWS if blocks])
def test_condition2_blocks_on_matching_active_review_run(review_run):
    decision = decide_release(_null_runner, REPO, snap(runs=[wrun(10, VG), review_run]))
    assert not decision.release
    assert decision.state == "pending"
    assert decision.description == f"held: waiting for {review_run['url']}"


@pytest.mark.parametrize("review_run", [run for run, blocks in _CONDITION2_ROWS if not blocks])
def test_condition2_releases_for_non_matching_review_run(review_run):
    decision = decide_release(_null_runner, REPO, snap(runs=[wrun(10, VG), review_run]))
    assert decision.release


def test_condition2_blocks_on_dispatched_review_run_for_any_head():
    dispatched = wrun(20, OCR, status="in_progress", title=f"{OCR} PR#{PR}")
    assert not decide_release(_null_runner, REPO, snap(runs=[wrun(10, VG), dispatched])).release


def test_condition3_deferral_naming_head_holds():
    decision = decide_release(_null_runner, REPO, snap(comments=[f"{DEFERRAL_MARKER} head={HEAD} reason=ocr"]))
    assert not decision.release
    assert decision.description == "held: waiting for loop (OCR deferral)"


def test_condition3_deferral_naming_other_head_releases():
    assert decide_release(_null_runner, REPO, snap(comments=[f"{DEFERRAL_MARKER} head={OTHER} reason=ocr"])).release


def test_self_heal_when_deferral_names_head_and_no_review_run_active():
    decision = decide_release(_null_runner, REPO, snap(comments=[f"{DEFERRAL_MARKER} head={HEAD} reason=ocr"]))
    assert decision.self_heal_loop
    assert not decision.release


def test_no_self_heal_when_review_run_active():
    runs = [wrun(10, VG), wrun(20, OCR, status="in_progress", title=f"{OCR} PR#{PR}")]
    decision = decide_release(_null_runner, REPO, snap(runs=runs, comments=[f"{DEFERRAL_MARKER} head={HEAD} reason=ocr"]))
    assert not decision.self_heal_loop
    assert not decision.release


def test_condition4_green_head_without_loop_run_releases():
    assert decide_release(_null_runner, REPO, snap()).release


def test_condition4_completed_loop_run_for_head_releases():
    runs = [wrun(10, VG), wrun(20, LOOP, status="completed", title=f"{LOOP} PR#{PR} {HEAD[:7]}")]
    assert decide_release(_null_runner, REPO, snap(runs=runs)).release


def test_operator_override_releases_while_tier0_running():
    decision = decide_release(_null_runner, REPO, snap(check_runs=[check("Lint", None, status="in_progress")]), release_head=HEAD)
    assert decision.release and decision.state == "pending" and decision.description == "running"


def test_operator_override_for_other_head_is_ignored():
    decision = decide_release(_null_runner, REPO, snap(check_runs=[check("Lint", None, status="in_progress")]), release_head=OTHER)
    assert not decision.release and decision.description == "held: tier 0 running"


def test_red_on_plain_head_holds_without_rerun():
    decision = decide_release(_null_runner, REPO, snap(check_runs=[check("Lint", "failure", run_id=5)], runs=[wrun(10, VG)]))
    assert decision.state == "pending"
    assert decision.description == "held: tier 0 red (Lint)"
    assert decision.rerun_run_ids == () and decision.regression is None


def test_repair_head_regression_attempt1_reruns_once():
    checks = [check("Unit tests", "failure", run_id=55)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 1})), REPO,
        snap(
            check_runs=checks,
            runs=[wrun(10, VG), wrun(55, VG)],
            comments=repair_comments(),
            parent_check_runs=[check("Unit tests", "success")],
        )
    )
    assert decision.state == "pending"
    assert decision.description == "held: rerun of Unit tests (attempt 2)"
    assert decision.rerun_run_ids == (55,)
    assert decision.regression is None


def test_repair_head_regression_attempt2_is_failure_with_report():
    checks = [check("Unit tests", "failure", run_id=55)]
    runs = [wrun(10, VG), wrun(55, VG)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 2})), REPO,
        snap(check_runs=checks, runs=runs, comments=repair_comments(), parent_check_runs=[check("Unit tests", "success")])
    )
    assert decision.state == "failure"
    assert decision.description == "repair regression: Unit tests; see comment"
    report = decision.regression
    assert report.head == HEAD and report.base_head == BASE and report.repair_head == HEAD
    assert report.checks == ("Unit tests",)
    assert report.attribution == "Unit tests=regression"
    body = report.comment_body()
    assert body.startswith(f"repair-regression head={HEAD}")
    assert f"base_head={BASE}" in body and f"repair_head={HEAD}" in body
    assert "checks=Unit tests" in body and "attribution=Unit tests=regression" in body
    assert f"git revert --no-commit {BASE}..{HEAD}" in body


def test_repair_head_unattributed_attempt2_is_regression_failure():
    checks = [check("Unit tests", "failure", run_id=55)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 2})), REPO,
        snap(check_runs=checks, runs=[wrun(55, VG)], comments=repair_comments(),
             parent_check_runs=[check("Unit tests", "cancelled")])
    )
    assert decision.state == "failure"
    assert decision.regression.attribution == "Unit tests=unattributed"


def test_repair_head_pre_existing_on_parent_holds_without_rerun():
    checks = [check("Unit tests", "failure", run_id=55)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 1})), REPO,
        snap(check_runs=checks, runs=[wrun(55, VG)], comments=repair_comments(),
             parent_check_runs=[check("Unit tests", "failure")])
    )
    assert decision.state == "pending"
    assert decision.description == "held: tier 0 red (pre-existing on parent)"
    assert decision.rerun_run_ids == () and decision.regression is None


def test_repair_head_mixed_reruns_suspect_and_keeps_preexisting_out():
    checks = [check("Unit tests", "failure", run_id=55), check("Lint", "failure", run_id=66)]
    runs = [wrun(55, VG), wrun(66, VG)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 1, 66: 1})), REPO,
        snap(check_runs=checks, runs=runs, comments=repair_comments(),
             parent_check_runs=[check("Unit tests", "success"), check("Lint", "failure")])
    )
    assert decision.rerun_run_ids == (55,)
    assert decision.description == "held: rerun of Unit tests (attempt 2)"


def test_repair_head_mixed_attempt2_regression_names_only_confirmed():
    checks = [check("Unit tests", "failure", run_id=55), check("Lint", "failure", run_id=66)]
    runs = [wrun(55, VG), wrun(66, VG)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 2, 66: 1})), REPO,
        snap(check_runs=checks, runs=runs, comments=repair_comments(),
             parent_check_runs=[check("Unit tests", "success"), check("Lint", "failure")])
    )
    assert decision.state == "failure"
    assert decision.regression.checks == ("Unit tests",)


def test_repair_meta_for_other_head_is_not_a_repair_head():
    checks = [check("Unit tests", "failure", run_id=55)]
    decision = decide_release(
        FakeGh(routes(check_runs=checks, run_attempts={55: 2})), REPO,
        snap(check_runs=checks, runs=[wrun(55, VG)], comments=repair_comments(head=OTHER),
             parent_check_runs=[check("Unit tests", "success")])
    )
    assert decision.state == "pending" and decision.description == "held: tier 0 red (Unit tests)"
    assert decision.regression is None


def test_red_check_without_run_id_cannot_rerun():
    checks = [check("Unit tests", "failure")]
    decision = decide_release(
        FakeGh(routes(check_runs=checks)), REPO,
        snap(check_runs=checks, runs=[], comments=repair_comments(), parent_check_runs=[check("Unit tests", "success")])
    )
    assert decision.rerun_run_ids == ()
    assert decision.state == "failure"


def test_status_description_is_truncated_to_140_chars():
    names = [f"Very long check name number {i}" for i in range(12)]
    checks = [check(name, "failure", run_id=55) for name in names]
    decision = decide_release(_null_runner, REPO, snap(check_runs=checks, runs=[wrun(10, VG)]))
    assert len(decision.description) <= 140
    assert decision.description.endswith("...")


def test_short_description_is_not_truncated():
    decision = decide_release(_null_runner, REPO, snap(check_runs=[check("Lint", "failure")]))
    assert decision.description == "held: tier 0 red (Lint)"



class FakeGh:
    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        line = " ".join(args)
        for prefix, reply in self.routes.items():
            if line.startswith(prefix):
                return reply
        return ""

    def mutations(self):
        return [c for c in self.calls if c[0] in ("workflow", "run") or "-X" in c]


def routes(*, comments=(), check_runs=(), parent_runs=None, statuses=(), current=HEAD, run_attempts=None, jobs=None):
    run_attempts = run_attempts or {}
    table = {
        **{
            f"api repos/{REPO}/actions/runs/{run_id}": json.dumps({"run_attempt": attempt})
            for run_id, attempt in run_attempts.items()
        },
        f"api --paginate repos/{REPO}/issues/{PR}/comments": json.dumps(
            [{"body": body} for body in comments]
        ),
        f"api --paginate repos/{REPO}/commits/{HEAD}/check-runs": json.dumps({"check_runs": list(check_runs)}),
        f"api repos/{REPO}/commits/{HEAD}/statuses": json.dumps(list(statuses)),
        f"pr view {PR}": current + "\n",
    }
    if parent_runs is not None:
        table[f"api --paginate repos/{REPO}/commits/{BASE}/check-runs"] = json.dumps(
            {"check_runs": list(parent_runs)}
        )
    for (run_id, attempt), items in (jobs or {}).items():
        table[f"api --paginate repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs"] = json.dumps(
            {"total_count": len(items), "jobs": list(items)}
        )
    return table


PR_JSON = {"number": PR, "headRefName": "feat/x", "headRefOid": HEAD}


def test_release_path_posts_status_and_dispatches_with_inputs():
    gh = FakeGh(boundary_routes(check_runs=all_green_checks()))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert result["release"] and result["status_posted"]
    assert ["api", "-X", "POST", f"repos/{REPO}/statuses/{HEAD}", "-f", "state=pending",
            "-f", "context=heavy-validation", "-f", "description=running"] in gh.calls
    assert ["workflow", "run", "validation-gates.yml", "--repo", REPO, "--ref", "main",
            "-f", f"pr_number={PR}", "-f", f"head_sha={HEAD}", "-f", "gate=heavy"] in gh.calls


def test_dispatch_rejection_holds_head_with_rebase_hint():
    class RejectingGh(FakeGh):
        def __call__(self, args):
            if args[0] == "workflow":
                raise ha.GhError("gh workflow run failed: unexpected inputs")
            return super().__call__(args)

    gh = RejectingGh(boundary_routes(check_runs=all_green_checks()))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert "validation-gates.yml" in result["dispatch_error"]
    assert ["api", "-X", "POST", f"repos/{REPO}/statuses/{HEAD}", "-f", "state=pending",
            "-f", "context=heavy-validation",
            "-f", "description=held: heavy dispatch rejected; rebase the branch"] in gh.calls


def test_dry_run_mutates_nothing():
    gh = FakeGh(boundary_routes(check_runs=all_green_checks()))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)], dry_run=True)
    assert result["dispatch"] == ["validation-gates.yml"]
    assert result["dry_run"] and gh.mutations() == []


def fresh_dispatch_gh(fresh_runs):
    table = boundary_routes(check_runs=all_green_checks())
    table[f"run list --repo {REPO} --workflow validation-gates.yml"] = json.dumps(fresh_runs)
    return FakeGh(table)


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_dispatch_is_skipped_when_a_fresh_read_shows_a_live_lap(status):
    live = wrun(30, VG, event="workflow_dispatch", status=status, conclusion=None)
    gh = fresh_dispatch_gh([live])
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert result["dispatch"] == ["validation-gates.yml"]
    assert result["dispatch_skipped"] == ["validation-gates.yml"]
    assert not any(call[:2] == ["workflow", "run"] for call in gh.calls)


def test_dispatch_proceeds_when_the_fresh_read_shows_a_finished_lap():
    for conclusion in ("success", "failure"):
        done = wrun(30, VG, event="workflow_dispatch", conclusion=conclusion)
        gh = fresh_dispatch_gh([done])
        result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
        assert result["dispatch"] == ["validation-gates.yml"]
        assert not result.get("dispatch_skipped")
        assert any(call[:3] == ["workflow", "run", "validation-gates.yml"] for call in gh.calls)


def test_dispatch_proceeds_when_the_fresh_read_shows_only_cancelled_or_other_head_laps():
    runs = [
        wrun(30, VG, event="workflow_dispatch", conclusion="cancelled"),
        wrun(31, VG, event="workflow_dispatch", status="in_progress", conclusion=None, head=OTHER),
    ]
    gh = fresh_dispatch_gh(runs)
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert "dispatch_skipped" not in result
    assert any(call[:3] == ["workflow", "run", "validation-gates.yml"] for call in gh.calls)


def test_fresh_dispatch_read_failure_fails_closed_without_dispatching():
    class FreshReadDown(FakeGh):
        def __call__(self, args):
            if list(args)[:2] == ["run", "list"]:
                raise ha.GhError("run list down")
            return super().__call__(args)

    gh = FreshReadDown(boundary_routes(check_runs=all_green_checks()))
    with pytest.raises(ha.GhError, match="run list down"):
        evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert not any(call[:2] == ["workflow", "run"] for call in gh.calls)


def test_status_dedupe_skips_identical_status():
    last = {"context": "heavy-validation", "state": "pending", "description": "running"}
    gh = FakeGh(boundary_routes(check_runs=all_green_checks(), statuses=[last]))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG), wrun(20, VG, event="workflow_dispatch",
                                                             status="in_progress", conclusion=None)])
    assert not result["status_posted"]
    assert not any("statuses" in " ".join(c) for c in gh.mutations())


def test_stale_head_has_no_mutations():
    gh = FakeGh(boundary_routes(check_runs=all_green_checks(), current=OTHER))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert result["stale"] is True
    assert gh.mutations() == []


def test_regression_path_posts_status_and_comment_once():
    checks = [c for c in all_green_checks() if c["name"] != "scan"] + [ci_check("scan", "lint-check.yml", "failure")]
    parent = [ci_check("scan", "lint-check.yml", "success")]
    runs = [wrun(10, VG), wrun(55, VG, attempt=2)]
    gh = FakeGh(boundary_routes(comments=repair_comments(), check_runs=checks, parent_runs=parent))
    result = evaluate_pr(gh, REPO, PR_JSON, runs)
    assert result["state"] == "failure" and result["regression_comment"]
    comment_posts = [c for c in gh.calls if c[:4] == ["api", "-X", "POST", f"repos/{REPO}/issues/{PR}/comments"]]
    assert len(comment_posts) == 1
    assert "repair-regression head=" + HEAD in comment_posts[0][-1]


def test_regression_comment_not_reposted_when_marker_exists():
    checks = [c for c in all_green_checks() if c["name"] != "scan"] + [ci_check("scan", "lint-check.yml", "failure")]
    parent = [ci_check("scan", "lint-check.yml", "success")]
    comments = repair_comments() + [f"repair-regression head={HEAD}\nhead={HEAD}"]
    gh = FakeGh(boundary_routes(comments=comments, check_runs=checks, parent_runs=parent))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(55, VG, attempt=2)])
    assert result["state"] == "failure" and not result["regression_comment"]
    assert not any(c[:3] == ["api", "-X", "POST"] and "issues" in c[3] for c in gh.calls)


def test_rerun_path_reruns_failed_run_and_posts_attempt_status():
    checks = [c for c in all_green_checks() if c["name"] != "scan"] + [ci_check("scan", "lint-check.yml", "failure")]
    parent = [ci_check("scan", "lint-check.yml", "success")]
    gh = FakeGh(boundary_routes(comments=repair_comments(), check_runs=checks, parent_runs=parent, run_attempts={302: 1}))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(55, VG)])
    assert result["rerun_run_ids"] == [302]
    assert ["run", "rerun", "302", "--failed", "--repo", REPO] in gh.calls
    assert any("description=held: rerun of scan (attempt 2)" in c for c in gh.calls)


def test_self_heal_path_dispatches_loop_with_failed_scope():
    comments = [f"{DEFERRAL_MARKER} head={HEAD} reason=ocr"]
    gh = FakeGh(boundary_routes(comments=comments, check_runs=all_green_checks()))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert result["self_heal_loop"] and not result["release"]
    assert ["workflow", "run", "pr-review-loop.yml", "--repo", REPO, "--ref", "main",
            "-f", f"pr_number={PR}", "-f", "rerun_scope=failed", "-f", f"head_sha={HEAD}"] in gh.calls


def test_hold_path_posts_status_without_dispatch():
    gh = FakeGh(boundary_routes([c for c in all_green_checks() if c["name"] != "scan"] + [ci_check("scan", "lint-check.yml", status="in_progress")]))
    result = evaluate_pr(gh, REPO, PR_JSON, [wrun(10, VG)])
    assert result["state"] == "pending" and result["description"] == "held: tier 0 not conclusive"
    assert result["dispatch"] == []
    assert not any(c[0] == "workflow" for c in gh.calls)


def test_run_gh_raises_on_nonzero_exit(monkeypatch):
    class Proc:
        returncode = 1
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Proc())
    with pytest.raises(ha.GhError, match="boom"):
        ha.run_gh(["pr", "list"])


def test_json_docs_decodes_concatenated_pages():
    assert _gh_json.json_docs('{"check_runs": [1]}\n{"check_runs": [2]}\n') == [{"check_runs": [1]}, {"check_runs": [2]}]


def _cli_routes():
    return {
        "pr list": json.dumps([
            {"number": PR, "headRefName": "feat/x", "headRefOid": HEAD, "isDraft": False, "isCrossRepository": False},
            {"number": 8, "headRefName": "draft", "headRefOid": OTHER, "isDraft": True, "isCrossRepository": False},
            {"number": 9, "headRefName": "fork", "headRefOid": OTHER, "isDraft": False, "isCrossRepository": True},
        ]),
        "run list": json.dumps([wrun(10, VG)]),
        f"api --paginate repos/{REPO}/issues/{PR}/comments": "[]",
        f"api --paginate repos/{REPO}/commits/{HEAD}/check-runs": json.dumps({"check_runs": all_green_checks()}),
        f"api --paginate repos/{REPO}/pulls/{PR}/files": json.dumps(DOCS_FILES),
        f"api --paginate repos/{REPO}/actions/runs?head_sha={HEAD}": json.dumps({"workflow_runs": all_suite_runs()}),
        f"api repos/{REPO}/commits/{HEAD}/statuses": "[]",
        f"pr view {PR}": HEAD + "\n",
    }


def test_main_prints_one_json_line_per_same_repo_non_draft_pr(capsys):
    gh = FakeGh(_cli_routes())
    assert main(["--repo", REPO, "--dry-run"], runner=gh) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["pr"] == PR


def test_main_pr_filter_and_release_head_override(capsys):
    gh = FakeGh(_cli_routes())
    assert main(["--repo", REPO, "--pr", str(PR), "--release-head", HEAD, "--dry-run"], runner=gh) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["release"] and result["dispatch"] == ["validation-gates.yml"]


def test_own_loop_run_does_not_hold_the_head_it_is_evaluating(capsys, monkeypatch):
    own_loop = wrun(11, LOOP, status="in_progress", conclusion=None, title=f"{LOOP} PR#{PR}")
    routes_map = _cli_routes()
    routes_map["run list"] = json.dumps([wrun(10, VG), own_loop])

    monkeypatch.setenv("GITHUB_RUN_ID", "11")
    assert main(["--repo", REPO, "--pr", str(PR), "--dry-run"], runner=FakeGh(routes_map)) == 0
    own = json.loads(capsys.readouterr().out)
    assert own["release"] and own["dispatch"] == ["validation-gates.yml"]

    monkeypatch.setenv("GITHUB_RUN_ID", "99")
    assert main(["--repo", REPO, "--pr", str(PR), "--dry-run"], runner=FakeGh(routes_map)) == 0
    other = json.loads(capsys.readouterr().out)
    assert not other["release"]
    assert other["description"] == f"held: waiting for {own_loop['url']}"


def test_main_reports_error_per_pr_and_exits_nonzero(capsys):
    routes_map = _cli_routes()
    routes_map.pop(f"api --paginate repos/{REPO}/issues/{PR}/comments")

    def fake(args):
        if " ".join(args).startswith(f"api --paginate repos/{REPO}/issues/{PR}/comments"):
            raise ha.GhError("comments unavailable")
        return FakeGh(routes_map)(args)

    assert main(["--repo", REPO, "--dry-run"], runner=fake) == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {"error": "comments unavailable", "pr": PR}


def test_main_reports_list_failure_and_exits_nonzero(capsys):
    def fake(args):
        raise ha.GhError("auth")

    assert main(["--repo", REPO], runner=fake) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "auth"}


SUITE_RUN_IDS = {
    "validation-gates.yml": 301,
    "lint-check.yml": 302,
    "python-test.yml": 303,
    "docs-check.yml": 304,
    "merge-integrity.yml": 305,
    "lint.yml": 306,
    "build-gate.yml": 307,
    "summary-report.yml": 308,
    "body-lint.yml": 309,
}
REQUIRED_IDENTITIES = [
    ("validation-gates.yml", "Focused PR validation"),
    ("validation-gates.yml", "Detect changed validation scopes"),
    ("lint-check.yml", "scan"),
    ("python-test.yml", "Test hygiene scan"),
    ("validation-gates.yml", "focused-style-check"),
    ("validation-gates.yml", "Selected integration checks"),
    ("docs-check.yml", "repo-docs"),
    ("lint.yml", "Ruff correctness"),
    ("build-gate.yml", "Compile check"),
]
DOCS_FILES = [{"filename": "docs/readme.md"}]


def suite_run(workflow_file, *, event="pull_request", head=HEAD):
    run_id = SUITE_RUN_IDS[workflow_file]
    return {
        "id": run_id,
        "check_suite_id": run_id,
        "path": f".github/workflows/{workflow_file}",
        "event": event,
        "head_sha": head,
        "run_attempt": 1,
        "pull_requests": [{"number": PR}],
    }


def ci_check(name, workflow_file, conclusion="success", *, status="completed"):
    suite = SUITE_RUN_IDS[workflow_file]
    url = f"https://github.com/o/r/actions/runs/{suite}/job/1"
    return {
        "id": suite * 10 + len(name),
        "name": name,
        "head_sha": HEAD,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "check_suite": {"id": suite},
        "details_url": url,
        "html_url": url,
    }


def all_green_checks():
    return [ci_check(name, workflow) for workflow, name in REQUIRED_IDENTITIES]


def all_suite_runs():
    return [suite_run(workflow) for workflow in SUITE_RUN_IDS]


def boundary_routes(check_runs, *, workflow_runs=None, files=DOCS_FILES, **kwargs):
    table = routes(check_runs=check_runs, **kwargs)
    table[f"api --paginate repos/{REPO}/pulls/{PR}/files"] = json.dumps(files)
    table[f"api --paginate repos/{REPO}/actions/runs?head_sha={HEAD}"] = json.dumps(
        {"workflow_runs": all_suite_runs() if workflow_runs is None else workflow_runs}
    )
    return table


class FailingGh(FakeGh):
    def __init__(self, routes_map, fail_prefix):
        super().__init__(routes_map)
        self.fail_prefix = fail_prefix

    def __call__(self, args):
        if " ".join(args).startswith(self.fail_prefix):
            self.calls.append(list(args))
            raise ha.GhError("gh api failed: 502")
        return super().__call__(args)


def _state_posted(gh):
    return [" ".join(c) for c in gh.mutations() if "statuses" in " ".join(c)]


def test_all_required_tier0_green_releases():
    gh = FakeGh(boundary_routes(all_green_checks()))
    result = evaluate_pr(gh, REPO, PR_JSON, [])
    assert result["state"] == "success"
    assert result["release"] is True
    assert any("state=success" in line for line in _state_posted(gh))


def test_required_check_that_never_started_holds():
    checks = [c for c in all_green_checks() if c["name"] != "scan"]
    gh = FakeGh(boundary_routes(checks))
    result = evaluate_pr(gh, REPO, PR_JSON, [])
    assert result["state"] == "pending"
    assert result["release"] is False
    assert not any("state=success" in line for line in _state_posted(gh))


def test_same_named_check_from_other_workflow_does_not_satisfy_required_identity():
    checks = [c for c in all_green_checks() if c["name"] != "scan"]
    checks.append(ci_check("scan", "python-test.yml"))
    gh = FakeGh(boundary_routes(checks))
    result = evaluate_pr(gh, REPO, PR_JSON, [])
    assert result["release"] is False
    assert result["state"] == "pending"


def test_optional_failed_check_does_not_block_release():
    checks = all_green_checks() + [
        ci_check("Advisory cost report", "validation-gates.yml", "failure"),
        ci_check("Summary report", "summary-report.yml", "failure"),
    ]
    result = evaluate_pr(FakeGh(boundary_routes(checks)), REPO, PR_JSON, [])
    assert result["state"] == "success"
    assert result["release"] is True


def test_optional_running_check_does_not_block_release():
    checks = all_green_checks() + [
        ci_check("Advisory cost report", "validation-gates.yml", status="in_progress")
    ]
    result = evaluate_pr(FakeGh(boundary_routes(checks)), REPO, PR_JSON, [])
    assert result["state"] == "success"
    assert result["release"] is True


def test_required_red_check_follows_red_policy_and_holds():
    checks = [c for c in all_green_checks() if c["name"] != "scan"]
    checks.append(ci_check("scan", "lint-check.yml", "failure"))
    result = evaluate_pr(FakeGh(boundary_routes(checks)), REPO, PR_JSON, [])
    assert result["state"] == "pending"
    assert result["release"] is False


def test_required_lookup_error_never_releases_or_posts_status():
    gh = FailingGh(boundary_routes(all_green_checks()), f"api --paginate repos/{REPO}/pulls/{PR}/files")
    with pytest.raises(ha.GhError):
        evaluate_pr(gh, REPO, PR_JSON, [])
    assert gh.mutations() == []


def test_heavy_admission_skips_unlabeled_and_batch_member_prs_by_default(monkeypatch):
    monkeypatch.delenv("HEAVY_REQUIRE_BATCH", raising=False)
    for labels in ([], [{"name": "batch-queued"}], [{"name": "batch-sailed"}]):
        pr = {**PR_JSON, "labels": labels}
        result = evaluate_pr(FakeGh({}), REPO, pr, [])
        assert result["batched"] is True
        assert result["release"] is False
        assert result["dispatch"] == []


EMPTY_PR_JSON = {**PR_JSON, "baseRefName": "main"}


def _empty_diff_routes():
    table = routes(check_runs=all_green_checks())
    table[f"api --paginate repos/{REPO}/pulls/{PR}/files"] = json.dumps([])
    table[f"api --paginate repos/{REPO}/actions/runs?head_sha={HEAD}"] = json.dumps({"workflow_runs": []})
    return table


def test_empty_diff_pr_releases_without_dispatch():
    table = _empty_diff_routes()
    table[f"api repos/{REPO}/compare/main...{HEAD}"] = json.dumps({"files": [], "status": "identical"})
    gh = FakeGh(table)
    result = evaluate_pr(gh, REPO, EMPTY_PR_JSON, [])
    assert result["release"] and result["status_posted"]
    assert result["state"] == "success" and result["dispatch"] == []
    assert ["api", "-X", "POST", f"repos/{REPO}/statuses/{HEAD}", "-f", "state=success",
            "-f", "context=heavy-validation",
            "-f", "description=no changed files against the base branch"] in gh.calls
    assert not [c for c in gh.mutations() if c[0] == "workflow"]


def test_empty_files_listing_with_real_diff_still_raises():
    table = _empty_diff_routes()
    table[f"api repos/{REPO}/compare/main...{HEAD}"] = json.dumps(
        {"files": [{"filename": "x.py"}], "status": "ahead"}
    )
    gh = FakeGh(table)
    with pytest.raises(ha.GhError, match="no changed files"):
        evaluate_pr(gh, REPO, EMPTY_PR_JSON, [])


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (None, HEAD, False),
        (HEAD, "", False),
        (None, None, False),
        (HEAD[:6], HEAD, False),
        (HEAD[:7], HEAD, True),
        (HEAD, HEAD[:7], True),
        (HEAD, HEAD, True),
        (OTHER, HEAD, False),
    ],
)
def test_two_shas_are_the_same_from_a_seven_character_prefix(left, right, same):
    assert ha._same_sha(left, right) is same


@pytest.mark.parametrize("length", [0, ha.STATUS_DESCRIPTION_LIMIT, ha.STATUS_DESCRIPTION_LIMIT + 1])
def test_a_status_description_is_cut_only_past_the_limit(length):
    value = "x" * length
    expected = value if length <= ha.STATUS_DESCRIPTION_LIMIT else "x" * (ha.STATUS_DESCRIPTION_LIMIT - 3) + "..."
    assert ha._text(value) == expected


def test_tree_blobs_maps_files_only():
    entries = [{"type": "blob", "path": "a.py", "sha": "1"}, {"type": "tree", "path": "d", "sha": "2"}, {"type": "blob", "sha": "3"}]
    replies = iter([{"commit": {"tree": {"sha": "t"}}}, {"tree": entries}])
    assert ha._tree_blobs(lambda _args: json.dumps(next(replies)), REPO, HEAD) == {"a.py": "1"}


@pytest.mark.parametrize(
    ("replies", "message"),
    [
        ([{"commit": {}}], f"commit {HEAD[:7]} carries no tree sha"),
        ([{"commit": {"tree": {"sha": "t"}}}, {"truncated": True, "tree": []}], f"tree for {HEAD[:7]} is truncated; cannot verify inherited heavy evidence"),
    ],
)
def test_an_unreadable_tree_fails_closed(replies, message):
    remaining = iter(replies)
    with pytest.raises(ha.GhError) as error:
        ha._tree_blobs(lambda _args: json.dumps(next(remaining)), REPO, HEAD)
    assert str(error.value) == message


@pytest.mark.parametrize(
    ("pr", "reply", "empty"),
    [
        ({"baseRefName": "main", "headRefOid": HEAD}, {"files": []}, True),
        ({"baseRefName": "main", "headRefOid": HEAD}, {"files": [{}]}, False),
        ({"baseRefName": "main", "headRefOid": HEAD}, {}, False),
        ({"baseRefName": "", "headRefOid": HEAD}, {"files": []}, False),
        ({"baseRefName": "main", "headRefOid": ""}, {"files": []}, False),
    ],
)
def test_a_diff_is_empty_only_when_github_says_so(pr, reply, empty):
    assert ha._pr_diff_is_empty(lambda _args: json.dumps(reply), REPO, pr) is empty
