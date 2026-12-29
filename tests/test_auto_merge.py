import json
import tempfile
from dataclasses import replace

import pytest

from gh_batch_merge import _tier0 as tier0
from gh_batch_merge import auto_merge as am
from gh_batch_merge.auto_merge import Action, CheckRun, PrState, Snapshot, decide


@pytest.fixture(autouse=True)
def _allow_standalone_in_legacy_tests(monkeypatch):
    monkeypatch.setenv("AUTOMERGE_REQUIRE_BATCH", "off")

HEAD = "a1b2c3d" + "0" * 33
OLD = "e4f5a6b" + "0" * 33
REPO = "o/r"
T0 = "Lint"
FOCUSED = "Focused PR validation"
BASE = "b" * 40


def report_comment(head: str = HEAD, *, login: str = "github-actions[bot]", status: str = "complete") -> dict:
    marker = f"<!-- pr-report v1 base={BASE} head={head} version=1.0.0 status={status} -->"
    return {"user": {"login": login}, "body": f"{marker}\n## Summary report"}


def _proven_run(name: str, conclusion: str, workflow: str, **kwargs) -> CheckRun:
    """A completed pull_request run of its owning workflow on PR 7, newest attempt."""
    fields = {"run_id": 1, "run_attempt": 1, "check_id": 1, "pull_requests": (7,)}
    fields.update(kwargs)
    return CheckRun(name, "completed", conclusion, workflow=workflow, **fields)


def ok_pr(**overrides) -> PrState:
    number = overrides.get("number", 7)
    base = PrState(
        number=number,
        head_sha=HEAD,
        base_ref="main",
        cross_repo=False,
        draft=False,
        labels=(),
        body="",
        mergeable="MERGEABLE",
        check_runs=(CheckRun(T0, "completed", "success"),
                    _proven_run(FOCUSED, "success", "validation-gates.yml", pull_requests=(number,))),
        heavy_state="success",
        active_review=False,
        ocr_reviewed_head=HEAD,
        ocr_deferred=False,
        loop_success=True,
    )
    overrides.setdefault("report_head", overrides.get("head_sha", HEAD))
    return replace(base, **overrides)


ITEM_7 = {"number": 7, "head": {"sha": HEAD, "ref": "b", "repo": {"full_name": "o/r"}}, "base": {"ref": "main"},
          "labels": [], "body": ""}
RUNS_KEY = f"api --paginate repos/o/r/actions/runs?head_sha={HEAD}"
CHECKS_KEY = f"api --paginate repos/o/r/commits/{HEAD}/check-runs"


def green_routes(*, skip=(), omit=(), unknown=(), files=("README.md",), report=True):
    """Routes for a PR whose scope-required checks all ran green on a pull_request run, except as overridden."""
    from gh_batch_merge import _scope as validation_scope
    from gh_batch_merge import _tier0 as tier0_expected

    required = tier0_expected.expected_identities(validation_scope.select_scope(list(files), pull_request=True))
    check_runs, runs = [], []
    for i, identity in enumerate(required):
        name, owner = identity["name"], identity["workflow"]
        if name in omit:
            continue
        suite = 1000 + i
        conclusion = "skipped" if name in skip else "success"
        check_runs.append({"id": 900 + i, "name": name, "status": "completed", "conclusion": conclusion, "head_sha": HEAD,
                           "started_at": "2026-10-28T10:00:00Z", "check_suite": {"id": suite}})
        if name not in unknown:
            runs.append({"id": 500 + i, "run_attempt": 1, "check_suite_id": suite, "event": "pull_request",
                         "head_sha": HEAD, "pull_requests": [{"number": 7}],
                         "path": f".github/workflows/{owner}@refs/heads/b"})
    return {
        CHECKS_KEY: json.dumps({"check_runs": check_runs}),
        f"api repos/o/r/commits/{HEAD}/statuses": json.dumps([{"context": "heavy-validation", "state": "success"}]),
        "api --paginate repos/o/r/issues/7/comments": json.dumps(
            [{"body": f'{{"last_reviewed_head":"{HEAD}"}} ocr-review-state'}, *([report_comment()] if report else [])]
        ),
        RUNS_KEY: json.dumps({"workflow_runs": runs}),
        "api repos/o/r/actions/workflows/pr-review-loop.yml/runs": json.dumps({"workflow_runs": [{"conclusion": "success"}]}),
        "api --paginate repos/o/r/pulls/7/files": json.dumps([{"filename": f} for f in files]),
        "api --paginate repos/o/r/pulls/7/reviews": json.dumps([]),
        "api --paginate repos/o/r/pulls/7/comments": json.dumps([]),
    }


def _decide_main(routes, tmp_path, gh=None):
    state = tmp_path / "state.json"
    gh = gh or FakeGh({"api --paginate repos/o/r/pulls?": json.dumps([ITEM_7]),
                       "api repos/o/r/pulls/7": json.dumps({"mergeable": True}), **routes})
    assert am.main(["--repo", "o/r", "--state-file", str(state), "--dry-run"], gh=gh, git=FakeGit()) == 0
    return json.loads(state.read_text())["prs"][0]


def _with_extra_check(routes, name, conclusion, workflow="build-gate.yml"):
    checks = json.loads(routes[CHECKS_KEY])["check_runs"]
    runs = json.loads(routes[RUNS_KEY])["workflow_runs"]
    suite = 7000
    checks.append({"id": 9700, "name": name, "status": "completed", "conclusion": conclusion, "head_sha": HEAD,
                   "started_at": "2026-10-28T10:00:00Z", "check_suite": {"id": suite}})
    runs.append({"id": 5700, "run_attempt": 1, "check_suite_id": suite, "event": "pull_request",
                 "head_sha": HEAD, "pull_requests": [{"number": 7}],
                 "path": f".github/workflows/{workflow}@refs/heads/b"})
    routes[CHECKS_KEY] = json.dumps({"check_runs": checks})
    routes[RUNS_KEY] = json.dumps({"workflow_runs": runs})
    return routes


def test_all_scope_required_checks_green_on_pull_request_merges(tmp_path):
    assert _decide_main(green_routes(), tmp_path)["action"] == "merge"


def test_failing_non_required_blocking_check_holds(tmp_path):
    rec = _decide_main(_with_extra_check(green_routes(), "Integration tests (1/2)", "failure"), tmp_path)
    assert rec["action"] == "hold" and "blocking check failed: Integration tests (1/2) (failure)" in rec["reason"]


def test_skipped_non_required_check_still_merges(tmp_path):
    rec = _decide_main(_with_extra_check(green_routes(), "Integration tests (1/2)", "skipped"), tmp_path)
    assert rec["action"] == "merge", rec["reason"]


def test_failing_advisory_check_does_not_block(tmp_path):
    rec = _decide_main(_with_extra_check(green_routes(), "Summary report", "failure", "summary-report.yml"), tmp_path)
    assert rec["action"] == "merge", rec["reason"]


def test_missing_scope_required_check_holds(tmp_path):
    rec = _decide_main(green_routes(omit=("Focused PR validation",)), tmp_path)
    assert rec["action"] == "hold" and "tier-0 missing" in rec["reason"]


def test_selected_required_check_skipped_holds(tmp_path, monkeypatch):
    from gh_batch_merge import _scope

    _scope.register_scope_selector(
        lambda files, pull_request: {
            "schema_version": 1,
            "required_children": [],
            "selected_gates": [],
            "candidate_suites": [],
            "jobs": {"python_test_suite": {"selected": False, "reason": "test"}},
            "flags": {"specification": False},
            "expected_always": [
                {"workflow": "validation-gates.yml", "name": "Focused PR validation"},
                {"workflow": "validation-gates.yml", "name": "Detect changed validation scopes"},
            ],
        }
    )
    try:
        rec = _decide_main(green_routes(skip=("Detect changed validation scopes",)), tmp_path)
    finally:
        _scope.register_scope_selector(None)
    assert rec["action"] == "hold" and "required check skipped: Detect changed validation scopes" in rec["reason"]

def test_scope_deselected_skips_with_seams_success_merge(tmp_path, monkeypatch):
    from gh_batch_merge import _scope, _tier0

    monkeypatch.setattr(_tier0, "MATRIX_REUSED_CHECKS", frozenset({"Focused PR validation", "focused-style-check", "Selected integration checks"}))
    _scope.register_scope_selector(
        lambda files, pull_request: {
            "schema_version": 1,
            "required_children": [],
            "selected_gates": [],
            "candidate_suites": [],
            "jobs": {"python_test_suite": {"selected": False, "reason": "test"}},
            "flags": {"specification": False},
            "expected_always": [
                {"workflow": "validation-gates.yml", "name": "Focused PR validation"},
                {"workflow": "validation-gates.yml", "name": "Detect changed validation scopes"},
                {"workflow": "validation-gates.yml", "name": "focused-style-check"},
                {"workflow": "validation-gates.yml", "name": "Selected integration checks"},
            ],
        }
    )
    try:
        routes = green_routes(skip=(
            "Focused PR validation",
            "focused-style-check",
            "Selected integration checks",
        ))
        checks = json.loads(routes[CHECKS_KEY])["check_runs"]
        runs = json.loads(routes[RUNS_KEY])["workflow_runs"]
        suite, run_id = 9000, 8000
        names = {"Focused PR validation", "focused-style-check", "Selected integration checks", "Detect changed validation scopes"}
        for c in checks:
            if c["name"] in names:
                c["check_suite"]["id"] = suite
        vg = [r for r in runs if r["path"].startswith(".github/workflows/validation-gates.yml")]
        for r in vg:
            r["check_suite_id"] = suite; r["id"] = run_id
        runs = [r for r in runs if r not in vg] + vg[:1]
        routes[CHECKS_KEY] = json.dumps({"check_runs": checks})
        routes[RUNS_KEY] = json.dumps({"workflow_runs": runs})
        rec = _decide_main(routes, tmp_path)
    finally:
        _scope.register_scope_selector(None)
    assert rec["action"] == "merge", rec["reason"]



def test_required_check_without_owning_run_is_unknown_identity_and_holds(tmp_path):
    rec = _decide_main(green_routes(unknown=("Focused PR validation",)), tmp_path)
    assert rec["action"] == "hold" and "required check missing: validation-gates.yml: Focused PR validation" in rec["reason"]


def test_required_check_from_dispatch_run_does_not_count(tmp_path):
    routes = green_routes()
    runs = json.loads(routes[RUNS_KEY])["workflow_runs"]
    for run in runs:
        run["event"] = "workflow_dispatch"
    routes[RUNS_KEY] = json.dumps({"workflow_runs": runs})
    assert _decide_main(routes, tmp_path)["action"] == "hold"


def test_workflow_dispatch_review_loop_state_comment_satisfies_loop_coverage(tmp_path):
    routes = green_routes()
    routes["api repos/o/r/actions/workflows/pr-review-loop.yml/runs"] = json.dumps({"workflow_runs": []})
    base_comments = json.loads(routes["api --paginate repos/o/r/issues/7/comments"])
    state_ok = {
        "user": {"login": am.BOT_LOGIN},
        "body": (
            f"Reviewed head SHA: {HEAD}\n"
            "<!-- agent-pr-review-loop-state\n"
            + json.dumps({"head_sha": HEAD, "components": {"repair": {"state": "success"}}})
            + "\nagent-pr-review-loop-state -->"
        ),
    }
    routes["api --paginate repos/o/r/issues/7/comments"] = json.dumps([*base_comments, state_ok])
    assert _decide_main(routes, tmp_path)["action"] == "merge"

    state_held = {
        "user": {"login": am.BOT_LOGIN},
        "body": (
            f"Reviewed head SHA: {HEAD}\n"
            "<!-- agent-pr-review-loop-state\n"
            + json.dumps({"head_sha": HEAD, "components": {"repair": {"state": "held:tier0"}}})
            + "\nagent-pr-review-loop-state -->"
        ),
    }
    routes["api --paginate repos/o/r/issues/7/comments"] = json.dumps([*base_comments, state_held])
    rec = _decide_main(routes, tmp_path)
    assert rec["action"] == "hold" and rec["reason"] == "review-loop not covered"


def test_verified_current_run_reuse_does_not_hold_merge(monkeypatch):
    from gh_batch_merge import _tier0

    monkeypatch.setattr(_tier0, "MATRIX_REUSED_CHECKS", frozenset({FOCUSED, "focused-style-check"}))
    checks = (
        _proven_run(FOCUSED, "skipped", "validation-gates.yml"),
        _proven_run("focused-style-check", "skipped", "validation-gates.yml"),
        _proven_run("Matrix reuse verified", "success", "validation-gates.yml"),
    )
    required = (("validation-gates.yml", FOCUSED), ("validation-gates.yml", "focused-style-check"))
    assert decide(Snapshot(pr=ok_pr(check_runs=checks, required_checks=required))).kind == "merge"


def test_advisory_failed_or_queued_checks_do_not_hold_merge():
    checks = (*ok_pr().check_runs,
              _proven_run("Summary report", "failure", "summary-report.yml"),
              CheckRun("CI report", "queued", None, workflow="metrics-report.yml", run_id=3,
                       run_attempt=1, pull_requests=(7,)))
    assert decide(Snapshot(pr=ok_pr(check_runs=checks))).kind == "merge"


def test_failed_or_queued_blocking_checks_hold_merge():
    failed = (*ok_pr().check_runs, _proven_run("Integration tests (1/2)", "failure", "build-gate.yml"))
    queued = (*ok_pr().check_runs, CheckRun("Integration tests (1/2)", "queued", None, workflow="build-gate.yml", run_id=3, run_attempt=1, pull_requests=(7,)))
    assert decide(Snapshot(pr=ok_pr(check_runs=failed))).kind == "hold"
    assert decide(Snapshot(pr=ok_pr(check_runs=queued))).kind == "hold"


def test_failed_plan_lookup_holds_instead_of_dropping_requirements(tmp_path):
    inner = FakeGh({"api --paginate repos/o/r/pulls?": json.dumps([ITEM_7]),
                    "api repos/o/r/pulls/7": json.dumps({"mergeable": True}), **green_routes()})

    def gh(args):
        if " ".join(args).startswith("api --paginate repos/o/r/pulls/7/files"):
            raise am.GhError("files lookup failed")
        return inner(args)

    rec = _decide_main({}, tmp_path, gh=gh)
    assert rec["action"] == "hold" and "files lookup failed" in rec["reason"]


def test_runs_on_later_pages_still_prove_required_checks(tmp_path):
    routes = green_routes()
    runs = json.loads(routes[RUNS_KEY])["workflow_runs"]
    routes[RUNS_KEY] = json.dumps({"workflow_runs": []}) + "\n" + json.dumps({"workflow_runs": runs})
    assert _decide_main(routes, tmp_path)["action"] == "merge"


def test_same_named_check_in_another_workflow_does_not_mask_a_red_run():
    checks = (
        CheckRun("scan", "completed", "success", run_id=1, workflow="a.yml", run_attempt=1, pull_requests=(7,)),
        CheckRun("scan", "completed", "failure", run_id=2, workflow="b.yml", run_attempt=1, pull_requests=(7,)),
        _proven_run(FOCUSED, "success", "validation-gates.yml"),
    )
    assert "tier-0 red: scan" in decide(Snapshot(pr=ok_pr(check_runs=checks, required_checks=(("b.yml", "scan"),)))).reason


def test_newer_attempt_of_the_same_workflow_supersedes_an_old_failure():
    checks = (
        CheckRun(T0, "completed", "failure", run_id=1, run_attempt=1, workflow="validation-gates.yml", pull_requests=(7,)),
        CheckRun(T0, "completed", "success", run_id=1, run_attempt=2, workflow="validation-gates.yml", pull_requests=(7,)),
        _proven_run(FOCUSED, "success", "validation-gates.yml", run_attempt=2),
    )
    assert decide(Snapshot(pr=ok_pr(check_runs=checks, required_checks=(("validation-gates.yml", T0),)))).kind == "merge"


def kind(snap: Snapshot) -> str:
    return decide(snap).kind


def test_tier0_classifier_is_the_tier0_module():
    assert am.is_tier0(T0)
    assert not am.is_tier0(sorted(tier0.TIER1_JOB_NAMES)[0])


def test_eligible_green_pr_merges_with_head_sha():
    action = decide(Snapshot(pr=ok_pr()))
    assert action == Action("merge", "all gates green", 7, head_sha=HEAD)


def test_defer_heavy_ignores_only_the_heavy_gate():
    assert decide(Snapshot(pr=ok_pr(heavy_state=None)), defer_heavy=True).kind == "merge"
    assert decide(Snapshot(pr=ok_pr(heavy_state=None, report_head="")), defer_heavy=True).kind == "merge"
    assert decide(Snapshot(pr=ok_pr(heavy_state=None))).kind == "hold"
    for override in ({"ocr_reviewed_head": ""}, {"loop_success": False}, {"mergeable": "CONFLICTING"}, {"check_runs": ()}):
        assert decide(Snapshot(pr=ok_pr(heavy_state=None, **override)), defer_heavy=True).kind == "hold", override


def test_a_batched_member_cannot_land_alone_even_with_green_heavy():
    action = decide(Snapshot(pr=ok_pr(labels=("queue-batched",), heavy_state="success")), defer_heavy=True)
    assert action.kind == "hold"


@pytest.mark.parametrize(
    "pr_overrides, reason_fragment",
    [
        ({"check_runs": ()}, "tier-0 missing"),
        ({"check_runs": (CheckRun(T0, "in_progress", None, workflow="ci.yml", run_id=1, run_attempt=1, pull_requests=(7,)), _proven_run(FOCUSED, "success", "validation-gates.yml")), "required_checks": (("ci.yml", T0),)}, "tier-0 running"),
        ({"check_runs": (_proven_run(T0, "failure", "ci.yml"), _proven_run(FOCUSED, "success", "validation-gates.yml")), "required_checks": (("ci.yml", T0),)}, "tier-0 red"),
        ({"check_runs": (CheckRun(T0, "completed", "success"),)}, "required check missing"),
        ({"check_runs": (CheckRun(T0, "completed", "success"), _proven_run(FOCUSED, "success", "validation-gates.yml", event=""))}, "required check missing"),
        ({"check_runs": (CheckRun(T0, "completed", "success"), _proven_run(FOCUSED, "success", "validation-gates.yml", event="workflow_dispatch"))}, "required check missing"),
        ({"heavy_state": None}, "heavy-validation not success"),
        ({"heavy_state": "pending"}, "heavy-validation not success"),
        ({"active_review": True}, "active review run"),
        ({"ocr_reviewed_head": ""}, "ocr-review not covered"),
        ({"ocr_deferred": True}, "ocr-review deferred"),
        ({"loop_success": False}, "review-loop not covered"),
        ({"mergeable": "CONFLICTING"}, "not MERGEABLE"),
        ({"labels": ("hold",)}, "hold label"),
        ({"labels": ("do-not-merge",)}, "hold label"),
        ({"labels": ("queue-batched",)}, "batched into a merge candidate"),
        ({"body": "Please DO NOT MERGE yet"}, "opt-out"),
        ({"body": "x <!-- no-auto-merge --> y"}, "opt-out"),
    ],
)
def test_hold_reasons(pr_overrides, reason_fragment):
    action = decide(Snapshot(pr=ok_pr(**pr_overrides)))
    assert action.kind == "hold", action
    assert reason_fragment in action.reason


@pytest.mark.parametrize(
    "pr_overrides, reason_fragment",
    [
        ({"draft": True}, "draft"),
        ({"cross_repo": True}, "cross-repo"),
        ({"base_ref": "feature/x"}, "base not main"),
    ],
)
def test_skip_reasons(pr_overrides, reason_fragment):
    action = decide(Snapshot(pr=ok_pr(**pr_overrides)))
    assert action.kind == "skip"
    assert reason_fragment in action.reason


def test_stacked_top_on_non_main_base_is_eligible():
    lower = ok_pr(number=6, base_ref="main", head_sha=OLD, ocr_reviewed_head=OLD)
    top = ok_pr(number=7, base_ref="codex/lower")
    assert decide(Snapshot(pr=top, layers=(lower,))).kind == "merge-stack"


def test_stack_with_one_red_layer_holds_whole_stack():
    lower = ok_pr(number=6, heavy_state=None, head_sha=OLD, ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,)))
    assert action.kind == "hold"
    assert action.reason.startswith("layer #6")
    assert "heavy-validation not success" in action.reason


def test_stack_merges_top_via_merge_stack():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,)))
    assert action == Action("merge-stack", "all layers green", 7, head_sha=HEAD)


def test_restack_precedes_update_and_merge():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,), restack_needed=True))
    assert action.kind == "restack"


def test_restack_is_not_blocked_by_the_non_linear_heavy_status_it_resolves():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head=OLD, heavy_state="pending")
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,), restack_needed=True))
    assert action.kind == "restack"


def test_opt_out_still_blocks_restack():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(labels=("hold",)), layers=(lower,), restack_needed=True))
    assert action.kind == "hold"


def test_restack_action_when_upper_lacks_bot_commit():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,), restack_needed=True))
    assert action.kind == "restack"
    assert action.pr == 7


OLD_UPPER = "9" * 40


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
        return "[]"

    def writes(self):
        return [c for c in self.calls if "-X" in c]


def test_ocr_review_of_an_earlier_head_still_covers_the_pr():
    assert kind(Snapshot(pr=ok_pr(ocr_reviewed_head=OLD))) == "merge"


def test_execute_merge_puts_squash_with_evaluated_sha_then_deletes_the_branch():
    gh = FakeGh()
    am.execute(Action("merge", "all gates green", 7, head_sha=HEAD), Snapshot(pr=ok_pr(branch="b")), gh, None, "o/r", ".")
    assert gh.writes() == [
        ["api", "-X", "PUT", "repos/o/r/pulls/7/merge", "-f", "merge_method=squash", "-f", f"sha={HEAD}"],
        ["api", "-X", "DELETE", "repos/o/r/git/refs/heads/b"],
    ]


def test_execute_merge_keeps_a_branch_another_open_pr_builds_on():
    gh = FakeGh({"api repos/o/r/pulls?state=open&base=b": json.dumps([{"number": 8}])})
    am.execute(Action("merge", "all gates green", 7, head_sha=HEAD), Snapshot(pr=ok_pr(branch="b")), gh, None, "o/r", ".")
    assert [w[2] for w in gh.writes()] == ["PUT"]


def test_execute_solo_merge_refuses_when_local_merge_integrity_fails(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    gh = FakeGh()
    git = FakeGit()
    monkeypatch.setattr(
        am.subprocess,
        "run",
        lambda *args, **kwargs: type("Done", (), {"returncode": 1, "stdout": "", "stderr": "dropped lines"})(),
    )
    outcome = am.execute(
        Action("merge", "all gates green", 7, head_sha=HEAD),
        Snapshot(pr=ok_pr(branch="b", labels=("batch-solo",))),
        gh,
        git,
        "o/r",
        str(tmp_path),
    )
    assert outcome == "error: merge integrity failed"
    assert gh.writes() == []


def test_execute_batch_merge_skips_solo_merge_integrity_check(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    gh = FakeGh()
    git = FakeGit()
    called = []
    monkeypatch.setattr(am, "_solo_merge_integrity_ok", lambda *args, **kwargs: called.append(args) or False)
    outcome = am.execute(
        Action("merge", "all gates green", 7, head_sha=HEAD),
        Snapshot(pr=ok_pr(branch="b", labels=("batch",))),
        gh,
        git,
        "o/r",
        str(tmp_path),
    )
    assert outcome == "merged; branch deleted"
    assert called == []
    assert [w[2] for w in gh.writes()] == ["PUT", "DELETE"]


def test_execute_stack_uses_merge_async_on_top():
    gh = FakeGh()
    am.execute(Action("merge-stack", "all layers green", 7, head_sha=HEAD), Snapshot(pr=ok_pr()), gh, None, "o/r", ".")
    assert gh.writes()[0][3] == "repos/o/r/pulls/7/merge-async"


def test_execute_update_branch_sends_expected_head():
    gh = FakeGh()
    am.execute(Action("update-branch", "seam", 7, head_sha=HEAD), Snapshot(pr=ok_pr()), gh, None, "o/r", ".")
    assert gh.writes() == [
        ["api", "-X", "PUT", "repos/o/r/pulls/7/update-branch", "-f", f"expected_head_sha={HEAD}"]
    ]


class FakeGit:
    def __init__(self, rebase_code=0, push_code=0):
        self.rebase_code = rebase_code
        self.push_code = push_code
        self.calls = []

    def __call__(self, args, cwd):
        self.calls.append(list(args))
        if args[0] == "merge-base":
            return 0, OLD + "\n"
        if args[0] == "rebase" and args[1] == "--onto":
            return self.rebase_code, ""
        if args[0] == "push":
            return self.push_code, ""
        return 0, ""


def _stack_pair():
    lower = ok_pr(number=6, head_sha=HEAD, branch="lower", ocr_reviewed_head=HEAD)
    upper = ok_pr(number=7, head_sha=OLD_UPPER, branch="upper", base_ref="lower", ocr_reviewed_head=OLD_UPPER)
    return lower, upper


def test_restack_rebases_onto_new_lower_and_force_with_leases_upper():
    lower, upper = _stack_pair()
    git = FakeGit()
    outcome = am.restack(FakeGh(), git, "o/r", ".", lower, upper)
    assert outcome == "restacked"
    rebase = next(c for c in git.calls if c[0] == "rebase")
    assert rebase == ["rebase", "--onto", HEAD, OLD]
    push = next(c for c in git.calls if c[0] == "push")
    assert f"--force-with-lease=upper:{OLD_UPPER}" in push


def test_restack_conflict_aborts_holds_and_comments_once():
    lower, upper = _stack_pair()
    git = FakeGit(rebase_code=1)
    gh = FakeGh()
    assert am.restack(gh, git, "o/r", ".", lower, upper) == "conflict"
    assert ["rebase", "--abort"] in git.calls
    assert not any(c[0] == "push" for c in git.calls)
    posts = [c for c in gh.writes() if "POST" in c]
    assert len(posts) == 1 and "pulls/7" not in posts[0][3] and "issues/7/comments" in posts[0][3]


def test_restack_conflict_comment_is_deduped_by_marker():
    lower, upper = _stack_pair()
    marker = f"{am.RESTACK_MARKER} head={OLD_UPPER}"
    gh = FakeGh({"api --paginate": json.dumps([{"body": marker}])})
    am.restack(gh, FakeGit(rebase_code=1), "o/r", ".", lower, upper)
    assert gh.writes() == []


def test_dry_run_main_makes_no_writes_and_writes_state(tmp_path):
    item = {
        "number": 7,
        "head": {"sha": HEAD, "ref": "b", "repo": {"full_name": "o/r"}},
        "base": {"ref": "main"},
        "draft": False,
        "labels": [],
        "body": "",
    }
    routes = {
        "api --paginate repos/o/r/pulls?": json.dumps([item]),
        "api repos/o/r/pulls/7": json.dumps({"mergeable": True}),
        **green_routes(),
    }
    gh = FakeGh(routes)
    state = tmp_path / "state.json"
    assert am.main(["--repo", "o/r", "--state-file", str(state), "--dry-run"], gh=gh, git=FakeGit()) == 0
    assert gh.writes() == []
    data = json.loads(state.read_text())
    assert data["dry_run"] is True
    assert data["prs"][0]["number"] == 7
    assert data["prs"][0]["action"] == "merge"


def test_standing_approval_label_merges_a_held_heavy_pr():
    action = decide(Snapshot(pr=ok_pr(heavy_state="pending", labels=(am.APPROVED_HEAVY_LABEL,))))
    assert action == Action(
        "merge",
        "all gates green; heavy-validation held under the held-heavy-approved standing approval",
        7,
        head_sha=HEAD,
    )


def test_standing_approval_label_in_a_layer_names_the_layer_approval():
    lower = ok_pr(number=6, heavy_state="pending", labels=(am.APPROVED_HEAVY_LABEL,), head_sha=OLD,
                  ocr_reviewed_head=OLD)
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,)))
    assert action.kind == "merge-stack"
    assert action.reason.endswith("standing approval")


def test_standing_approval_label_does_not_excuse_any_other_gate():
    for overrides, fragment in [
        ({"check_runs": (_proven_run(T0, "failure", "ci.yml"), _proven_run(FOCUSED, "success", "validation-gates.yml")), "required_checks": (("ci.yml", T0),)}, "tier-0 red"),
        ({"active_review": True}, "active review run"),
        ({"ocr_reviewed_head": ""}, "ocr-review not covered"),
        ({"labels": ("hold", am.APPROVED_HEAVY_LABEL)}, "hold label"),
    ]:
        overrides.setdefault("labels", (am.APPROVED_HEAVY_LABEL,) + overrides.get("labels", ()))
        action = decide(Snapshot(pr=ok_pr(heavy_state="pending", **overrides)))
        assert action.kind == "hold"
        assert fragment in action.reason


def test_main_defers_the_sweep_when_the_core_budget_is_drained():
    gh = FakeGh({"api rate_limit": json.dumps({"resources": {"core": {"limit": 5000, "remaining": 51, "reset": 1}}})})
    with tempfile.TemporaryDirectory() as d:
        assert am.main(["--repo", "o/r", "--state-file", f"{d}/state.json", "--dry-run"], gh=gh, git=FakeGit()) == 0
    assert gh.calls == [["api", "rate_limit"]]


def test_main_evaluates_normally_when_the_budget_is_healthy():
    item = {"number": 7, "head": {"sha": HEAD, "ref": "b", "repo": {"full_name": "o/r"}}, "base": {"ref": "main"},
            "labels": [], "body": ""}
    routes = {
        "api rate_limit": json.dumps({"resources": {"core": {"limit": 5000, "remaining": 4909, "reset": 1}}}),
        "api --paginate repos/o/r/pulls?": json.dumps([item]),
        "api repos/o/r/pulls/7": json.dumps({"mergeable": True}),
        **green_routes(),
    }
    gh = FakeGh(routes)
    with tempfile.TemporaryDirectory() as d:
        assert am.main(["--repo", "o/r", "--state-file", f"{d}/state.json", "--dry-run"], gh=gh, git=FakeGit()) == 0
    assert gh.writes() == []


def test_same_name_from_another_workflow_does_not_fulfill_required_identity():
    checks = (
        CheckRun(T0, "completed", "success", run_id=1, run_attempt=1, workflow="other.yml", pull_requests=(7,)),
        _proven_run(FOCUSED, "success", "validation-gates.yml"),
    )
    action = decide(Snapshot(pr=ok_pr(check_runs=checks, required_checks=(("validation-gates.yml", T0),))))
    assert action.kind == "hold" and "required check missing: validation-gates.yml: Lint" in action.reason


def test_older_attempt_green_does_not_hide_newer_skipped_identity():
    checks = (
        CheckRun(T0, "completed", "success", run_id=1, run_attempt=1, workflow="validation-gates.yml", pull_requests=(7,)),
        CheckRun(T0, "completed", "skipped", run_id=1, run_attempt=2, workflow="validation-gates.yml", pull_requests=(7,)),
        _proven_run(FOCUSED, "success", "validation-gates.yml", run_attempt=2),
    )
    action = decide(Snapshot(pr=ok_pr(check_runs=checks, required_checks=(("validation-gates.yml", T0),))))
    assert action.kind == "hold"

def test_standing_ocr_waiver_label_merges_an_uncovered_ocr_pr():
    action = decide(Snapshot(pr=ok_pr(ocr_reviewed_head="", labels=(am.APPROVED_OCR_WAIVER_LABEL,))))
    assert action == Action(
        "merge",
        "all gates green; ocr-review uncovered under the ocr-waived standing approval",
        7,
        head_sha=HEAD,
    )


def test_standing_ocr_waiver_label_in_a_layer_names_the_layer_waiver():
    lower = ok_pr(number=6, head_sha=OLD, ocr_reviewed_head="", labels=(am.APPROVED_OCR_WAIVER_LABEL,))
    action = decide(Snapshot(pr=ok_pr(), layers=(lower,)))
    assert action == Action(
        "merge-stack",
        "all layers green; ocr-review uncovered under the ocr-waived standing approval",
        7,
        head_sha=HEAD,
    )


def test_standing_ocr_waiver_label_does_not_excuse_any_other_gate():
    for overrides, fragment in [
        ({"heavy_state": "pending"}, "heavy-validation not success"),
        ({"loop_success": False}, "review-loop not covered"),
        ({"labels": ("hold", am.APPROVED_OCR_WAIVER_LABEL)}, "hold label"),
        ({"ocr_deferred": True}, "ocr-review deferred"),
    ]:
        overrides.setdefault("labels", (am.APPROVED_OCR_WAIVER_LABEL,) + overrides.get("labels", ()))
        action = decide(Snapshot(pr=ok_pr(ocr_reviewed_head="", **overrides)))
        assert action.kind == "hold"
        assert fragment in action.reason


def test_stale_or_missing_report_does_not_hold_merge():
    assert decide(Snapshot(pr=ok_pr(report_head=OLD))).kind == "merge"
    assert decide(Snapshot(pr=ok_pr(report_head=""))).kind == "merge"


def test_report_head_ignores_forged_and_incomplete_picks_newest_complete():
    forged = report_comment(login="someone")
    incomplete = report_comment(status="incomplete")
    assert am._report_head([forged]) == ""
    assert am._report_head([incomplete]) == ""
    assert am._report_head([report_comment(OLD), report_comment(HEAD)]) == HEAD
    assert am._report_head([report_comment(HEAD), forged]) == HEAD
    assert am._report_head([report_comment(OLD), report_comment(HEAD, status="incomplete")]) == ""
    assert am._report_head([report_comment(OLD, status="incomplete"), report_comment(HEAD)]) == HEAD


def test_report_head_accepts_a_trusted_app_bot_report():
    assert am._report_head([report_comment(login="github-actions[bot]")]) == HEAD
    assert am._report_head([report_comment(login="mallory")]) == ""


def test_report_head_reads_the_marker_only_from_the_first_line():
    embedded = {
        "user": {"login": am.BOT_LOGIN},
        "body": f"restack echo quoting an older report\n{report_comment(HEAD)['body']}",
    }
    assert am._report_head([embedded]) == ""
    assert am._report_head([embedded, report_comment(OLD)]) == OLD


def test_report_on_a_later_comment_page_still_proves_the_head(tmp_path):
    routes = green_routes(report=False)
    first_page = routes["api --paginate repos/o/r/issues/7/comments"]
    routes["api --paginate repos/o/r/issues/7/comments"] = first_page + "\n" + json.dumps([report_comment()])
    assert _decide_main(routes, tmp_path)["action"] == "merge"


def test_stale_report_on_the_wire_does_not_hold_the_merge(tmp_path):
    routes = green_routes(report=False)
    first_page = json.loads(routes["api --paginate repos/o/r/issues/7/comments"])
    routes["api --paginate repos/o/r/issues/7/comments"] = json.dumps(first_page + [report_comment(OLD)])
    rec = _decide_main(routes, tmp_path)
    assert rec["action"] == "merge"


def _held_item():
    return {**ITEM_7, "labels": [{"name": "hold"}]}


def _held_routes():
    return {
        "api --paginate repos/o/r/pulls?": json.dumps([_held_item()]),
        "api repos/o/r/pulls/7": json.dumps({"mergeable": True}),
        "api user": "owner",
        **green_routes(),
    }


def test_forged_summary_marker_comment_never_changes_decide(tmp_path):
    forged = {"id": 9, "user": {"login": "mallory"}, "body": f"<!-- ci-merge-status v1 head={HEAD} action=merge -->\n" + report_comment(login="mallory")["body"]}
    routes = {**green_routes(), "api --paginate repos/o/r/issues/7/comments": json.dumps([forged])}
    rec = _decide_main(routes, tmp_path)
    assert rec["action"] == "hold"
    assert rec["reason"] == "ocr-review not covered"


def _held_snapshot() -> str:
    node = {
        "number": 7,
        "headRefOid": HEAD,
        "files": {"totalCount": 0, "nodes": []},
        "comments": {"totalCount": 0, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": None}}]},
    }
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [node]}
    return json.dumps({"data": {"repository": {"pullRequests": page}}})


def test_failed_summary_write_keeps_the_held_decision(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOMERGE_CI_SUMMARY", raising=False)
    gh = FakeGh({**_held_routes(), "api graphql": _held_snapshot()})

    def failing(args):
        if "-X" in args:
            raise am.GhError("boom")
        return gh(args)

    state = tmp_path / "state.json"
    assert am.main(["--repo", "o/r", "--state-file", str(state)], gh=failing, git=FakeGit()) == 0
    rec = json.loads(state.read_text())["prs"][0]
    assert rec["action"] == "hold"
    assert rec["reason"] == "hold label (hold)"
    assert rec["summary_error"] == "GhError: boom"


def test_summary_off_writes_nothing_and_records_off(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMERGE_CI_SUMMARY", "off")
    gh = FakeGh(_held_routes())
    state = tmp_path / "state.json"
    assert am.main(["--repo", "o/r", "--state-file", str(state)], gh=gh, git=FakeGit()) == 0
    assert gh.writes() == []
    assert json.loads(state.read_text())["prs"][0]["summary"] == "off"


def test_owner_login_falls_back_for_github_app_integration_token(monkeypatch):
    monkeypatch.delenv("AUTO_MERGE_ACTOR", raising=False)

    def integration_gh(args):
        raise am.GhError("gh api user --jq failed: gh: Resource not accessible by integration (HTTP 403)")

    assert am._owner_login(integration_gh) == "github-actions[bot]"


def test_owner_login_uses_env_override(monkeypatch):
    monkeypatch.setenv("AUTO_MERGE_ACTOR", "custom-bot[bot]")

    def never_called(args):
        raise AssertionError("gh should not be called when AUTO_MERGE_ACTOR is set")

    assert am._owner_login(never_called) == "custom-bot[bot]"


def test_batch_enforcement_blocks_unlabeled_and_allows_batch_and_solo(monkeypatch):
    monkeypatch.delenv("AUTOMERGE_REQUIRE_BATCH", raising=False)
    unlabeled = decide(Snapshot(ok_pr(labels=())))
    assert unlabeled.kind == "hold"
    assert "batch" in unlabeled.reason

    queued = decide(Snapshot(ok_pr(labels=("batch-queued",))))
    assert queued.kind == "hold"

    sailed = decide(Snapshot(ok_pr(labels=("batch-sailed",))))
    assert sailed.kind == "hold"

    solo = decide(Snapshot(ok_pr(labels=("batch-solo",))))
    assert solo.kind == "merge"

    batch_pr = decide(Snapshot(ok_pr(labels=("batch",), ocr_reviewed_head=False, loop_success=False)))
    assert batch_pr.kind == "merge"


def test_unconsumed_post_repair_ocr_and_incomplete_report_hold_unless_waived():
    held = decide(Snapshot(ok_pr(unconsumed_ocr_ids=("ocr-101-1-aaaaaaaaaaaaaaaa",))))
    assert held.kind == "hold"
    assert "ocr-101-1-aaaaaaaaaaaaaaaa" in held.reason

    waived = decide(
        Snapshot(ok_pr(labels=(am.APPROVED_OCR_WAIVER_LABEL,), unconsumed_ocr_ids=("ocr-101-1-aaaaaaaaaaaaaaaa",)))
    )
    assert waived.kind == "merge"
    assert am.APPROVED_OCR_WAIVER_LABEL in waived.reason

    report_held = decide(Snapshot(ok_pr(repair_report_hold=True)))
    assert report_held.kind == "hold"
    assert "repair report incomplete" in report_held.reason


def _unit_item(number: int) -> tuple[dict, list]:
    head = {"sha": f"{number}" * 40, "ref": f"b{number}", "repo": {"full_name": "o/r"}}
    return {"number": number, "head": head, "base": {"ref": "main"}}, []


def _sweep(monkeypatch, tmp_path, kinds, *args, outcomes=None):
    """Run main over stubbed units; returns {number: (action, outcome)} and the numbers that were executed."""
    executed = []
    monkeypatch.setattr(am, "load_units", lambda _gh, _repo: [_unit_item(n) for n in kinds])
    monkeypatch.setattr(am, "build_snapshot", lambda _gh, _repo, item, _layers: Snapshot(pr=ok_pr(number=item["number"])))
    monkeypatch.setattr(am, "decide", lambda snap: Action(kinds[snap.pr.number], "r", snap.pr.number))
    monkeypatch.setattr(am, "_summaries", lambda *_: {})

    def execute(action, *_):
        executed.append(action.pr)
        result = (outcomes or {}).get(action.pr, "merged")
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(am, "execute", execute)
    state = tmp_path / "state.json"
    assert am.main(["--repo", "o/r", "--state-file", str(state), *args], gh=FakeGh(), git=FakeGit()) == 0
    records = json.loads(state.read_text())["prs"]
    return {r["number"]: (r["action"], r["outcome"]) for r in records}, executed


DEFERRED = "deferred: one landing per invocation"


@pytest.mark.parametrize(
    ("kinds", "outcomes", "records", "executed"),
    [
        ({1: "merge", 2: "merge-stack", 3: "merge"}, {}, {1: ("merge", "merged"), 2: ("merge-stack", DEFERRED), 3: ("merge", DEFERRED)}, [1]),
        ({1: "merge", 2: "update-branch"}, {2: "update-branch requested"}, {1: ("merge", "merged"), 2: ("update-branch", "update-branch requested")}, [1, 2]),
        ({1: "update-branch", 2: "merge"}, {1: "update-branch requested"}, {1: ("update-branch", "update-branch requested"), 2: ("merge", "merged")}, [1, 2]),
        ({1: "merge", 2: "merge"}, {1: am.GhError("405")}, {1: ("merge", "error: 405"), 2: ("merge", "merged")}, [1, 2]),
        ({1: "restack", 2: "merge"}, {1: "conflict: a.py"}, {1: ("hold", "conflict: a.py"), 2: ("merge", "merged")}, [1, 2]),
        ({1: "hold", 2: "skip"}, {}, {1: ("hold", ""), 2: ("skip", "")}, []),
    ],
    ids=["one landing only", "a landing does not defer other actions", "other actions are not landings",
         "a failed landing leaves the slot free", "a restack conflict becomes a hold", "hold and skip do nothing"],
)
def test_a_sweep_lands_at_most_one_unit(monkeypatch, tmp_path, kinds, outcomes, records, executed):
    assert _sweep(monkeypatch, tmp_path, kinds, outcomes=outcomes) == (records, executed)


def test_a_sweep_for_one_pr_leaves_the_others_alone(monkeypatch, tmp_path):
    assert _sweep(monkeypatch, tmp_path, {1: "merge", 2: "merge"}, "--pr", "2") == ({2: ("merge", "merged")}, [2])


def test_a_dry_run_sweep_executes_nothing(monkeypatch, tmp_path):
    assert _sweep(monkeypatch, tmp_path, {1: "merge"}, "--dry-run") == ({1: ("merge", "")}, [])


@pytest.mark.parametrize(("remaining", "swept"), [(199, False), (200, True)])
def test_the_core_budget_floor_is_two_hundred(monkeypatch, tmp_path, remaining, swept):
    monkeypatch.delenv("AUTOMERGE_MIN_CORE_REMAINING", raising=False)
    state = tmp_path / "state.json"
    gh = FakeGh({"api rate_limit": json.dumps({"resources": {"core": {"remaining": remaining}}})})
    am.main(["--repo", "o/r", "--state-file", str(state)], gh=gh, git=FakeGit())
    assert state.exists() is swept


def _comment(number: int, login: str | None, body: str) -> dict:
    return {"id": number, "user": {"login": login} if login else None, "body": body}


MARKED = f"{am.SUMMARY_MARKER} v1 -->"


@pytest.mark.parametrize(
    ("comments", "found"),
    [
        ([], None),
        ([_comment(1, "mallory", MARKED)], None),
        ([_comment(1, None, MARKED)], None),
        ([_comment(1, "owner", "note")], None),
        ([_comment(1, "owner", f"quoted {MARKED}")], None),
        ([_comment(1, "owner", MARKED), _comment(2, "mallory", MARKED)], 1),
        ([_comment(1, "owner", MARKED), _comment(2, "owner", MARKED)], 2),
    ],
    ids=["none", "other author", "deleted author", "no marker", "marker inside", "owner beside a forgery", "newest wins"],
)
def test_the_sticky_summary_is_the_owners_newest_marked_comment(comments, found):
    sticky = am._sticky_summary(comments, "owner")
    assert (sticky and sticky["id"]) == found


@pytest.mark.parametrize(
    ("author", "ahead", "needed"),
    [(am.BOT_LOGIN, 1, True), (am.BOT_LOGIN, 0, False), ("owner", 1, False), (None, 1, False)],
)
def test_a_restack_is_needed_only_for_a_bot_commit_the_upper_layer_lacks(author, ahead, needed):
    gh = FakeGh({
        f"api repos/o/r/commits/{OLD}": json.dumps({"author": author and {"login": author}}),
        f"api repos/o/r/compare/{HEAD}...{OLD}": json.dumps({"ahead_by": ahead}),
    })
    assert am._restack_needed(gh, "o/r", ok_pr(head_sha=OLD), ok_pr()) is needed


def test_units_are_one_per_stack_and_one_per_standalone_pr():
    def item(number, stack=None, position=0, size=0):
        return {"number": number, "stack": stack and {"number": stack, "position": position, "size": size}}

    gh = FakeGh({"api --paginate repos/o/r/pulls?": json.dumps(
        [item(1), item(12, 5, 2, 2), item(23, 6, 3, 3), item(11, 5, 1, 2), item(22, 6, 2, 3), item(21, 6, 1, 3)]
    )})
    assert [(top["number"], [layer["number"] for layer in layers]) for top, layers in am.load_units(gh, "o/r")] == [
        (12, [11]), (23, [21, 22]), (1, []),
    ]


@pytest.mark.parametrize(("prefix", "matches"), [(HEAD[:6], False), (HEAD[:7], True), (HEAD, True), (HEAD + "0", True), (OLD[:7], False)])
def test_a_sha_matches_from_seven_characters(prefix, matches):
    assert am._sha_matches(prefix, HEAD) is matches


def test_a_blocked_tier0_check_is_named_in_the_hold():
    blocked = _proven_run(FOCUSED, "action_required", "validation-gates.yml")
    assert decide(Snapshot(pr=ok_pr(check_runs=(blocked,)))).reason == f"tier-0 blocked: {FOCUSED}"


def test_a_standing_approval_is_not_named_when_the_gate_did_not_block():
    action = decide(Snapshot(pr=ok_pr(labels=(am.APPROVED_HEAVY_LABEL, am.APPROVED_OCR_WAIVER_LABEL))))
    assert action == Action("merge", "all gates green", 7, head_sha=HEAD)


@pytest.mark.parametrize(
    "item",
    [
        {**ITEM_7, "labels": [{"name": "batch-sailed"}]},
        {**ITEM_7, "labels": [{"name": "hold"}]},
        {**ITEM_7, "draft": True},
    ],
    ids=["batched", "held", "draft"],
)
def test_snapshot_of_a_pr_held_by_its_listing_skips_the_mergeability_read(item):
    seen: list[str] = []

    def gh(args):
        seen.append(" ".join(args))
        path = args[-1]
        if path.endswith("/pulls/7/files?per_page=100"):
            return json.dumps([{"filename": "docs/a.md"}])
        if "/actions/" in path:
            return json.dumps({"workflow_runs": []})
        if "/check-runs" in path:
            return json.dumps({"check_runs": []})
        return "[]"

    state = am.build_pr(gh, REPO, item)

    assert state.mergeable == "UNKNOWN"
    assert f"api repos/{REPO}/pulls/7" not in seen
    assert decide(Snapshot(pr=state)).kind in {"hold", "skip"}


def test_snapshot_of_a_candidate_pr_still_reads_mergeability():
    seen: list[str] = []

    def gh(args):
        seen.append(" ".join(args))
        path = args[-1]
        if path == f"repos/{REPO}/pulls/7":
            return json.dumps({"mergeable": True})
        if path.endswith("/pulls/7/files?per_page=100"):
            return json.dumps([{"filename": "docs/a.md"}])
        if "/actions/" in path:
            return json.dumps({"workflow_runs": []})
        if "/check-runs" in path:
            return json.dumps({"check_runs": []})
        return "[]"

    assert am.build_pr(gh, REPO, ITEM_7).mergeable == "MERGEABLE"


def test_a_sweep_asks_for_its_own_login_once(monkeypatch, tmp_path):
    asked: list[str] = []
    logins: list[str] = []
    monkeypatch.delenv("AUTO_MERGE_ACTOR", raising=False)
    monkeypatch.setattr(am, "load_units", lambda _gh, _repo: [_unit_item(n) for n in (1, 2, 3)])
    monkeypatch.setattr(am, "build_snapshot", lambda _gh, _repo, item, _layers: Snapshot(pr=ok_pr(number=item["number"])))
    monkeypatch.setattr(am, "decide", lambda snap: Action("hold", "r", snap.pr.number))
    monkeypatch.setattr(am, "_upsert_summary", lambda _gh, _repo, _state, _action, login, _comments: logins.append(login) or "unchanged")

    def gh(args):
        if args[:2] == ["api", "user"]:
            asked.append("user")
            return "owner\n"
        return json.dumps({"resources": {"core": {"remaining": 5000}}})

    assert am.main(["--repo", "o/r", "--state-file", str(tmp_path / "s.json")], gh=gh, git=FakeGit()) == 0
    assert logins == ["owner"] * 3
    assert asked == ["user"]


def test_main_red_holds_merge_unless_overridden(tmp_path):
    held = decide(Snapshot(pr=ok_pr(main_red=True)))
    assert held.kind == "hold"
    assert held.reason == "main branch is red (add main-red-override label to bypass)"

    overridden = decide(Snapshot(pr=ok_pr(main_red=True, labels=(am.MAIN_RED_OVERRIDE_LABEL,))))
    assert overridden.kind == "merge"

    routes = {
        **green_routes(),
        "api repos/o/r/actions/runs?branch=main&event=push&per_page=10": json.dumps(
            {
                "workflow_runs": [
                    {
                        "id": 200,
                        "name": "Validation Gates",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": "f" * 40,
                        "created_at": "2026-12-25T10:00:00Z",
                    }
                ]
            }
        ),
    }
    rec = _decide_main(routes, tmp_path)
    assert rec["action"] == "hold"
    assert "main-red-override" in rec["reason"]


def test_is_main_red_checks_newest_head_and_ignores_stale_failures():
    red_gh = FakeGh(
        {
            "api repos/o/r/actions/runs?branch=main&event=push&per_page=10": json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 102,
                            "name": "Lint",
                            "status": "completed",
                            "conclusion": "timed_out",
                            "head_sha": "2" * 40,
                            "created_at": "2026-12-25T12:00:00Z",
                        },
                        {
                            "id": 101,
                            "name": "Validation Gates",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": "2" * 40,
                            "created_at": "2026-12-25T11:55:00Z",
                        },
                    ]
                }
            )
        }
    )
    assert am.is_main_red(red_gh, REPO) is True

    recovered_gh = FakeGh(
        {
            "api repos/o/r/actions/runs?branch=main&event=push&per_page=10": json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 104,
                            "name": "Validation Gates",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": "3" * 40,
                            "created_at": "2026-12-25T13:00:00Z",
                        },
                        {
                            "id": 103,
                            "name": "Validation Gates",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_sha": "2" * 40,
                            "created_at": "2026-12-25T11:00:00Z",
                        },
                    ]
                }
            )
        }
    )
    assert am.is_main_red(recovered_gh, REPO) is False

    def failing_gh(_args):
        raise am.GhError("rate limited")

    assert am.is_main_red(failing_gh, REPO) is False


def test_bot_pr_protected_paths_hold_unless_approved_and_owner_pr_passes(tmp_path, monkeypatch):
    import re
    monkeypatch.setattr(am, "LANE_C_PROTECTED_PREFIXES", (".github/workflows/", ".pre-commit-config.yaml", "src/gh_batch_merge/auto_merge.py"))
    monkeypatch.setattr(am, "LANE_C_AUTH_MIGRATION_RE", re.compile(r"^src/(?:backend|services)/app/.*(?:auth|migration|billing).*\.py$"))
    protected = am.classify_protected_paths(
        [
            "docs/notes.md",
            "./.github/workflows/ci.yml",
            ".pre-commit-config.yaml",
            "src/gh_batch_merge/auto_merge.py",
            "src/backend/app/auth_service.py",
            "src/services/app/billing_sync.py",
        ]
    )
    assert protected == (
        ".github/workflows/ci.yml",
        ".pre-commit-config.yaml",
        "src/gh_batch_merge/auto_merge.py",
        "src/backend/app/auth_service.py",
        "src/services/app/billing_sync.py",
    )

    bot_held = decide(Snapshot(pr=ok_pr(is_bot_pr=True, protected_paths=protected)))
    assert bot_held.kind == "hold"
    assert "protected paths" in bot_held.reason
    assert am.PROTECTED_PATH_APPROVED_LABEL in bot_held.reason

    bot_approved = decide(
        Snapshot(pr=ok_pr(is_bot_pr=True, protected_paths=protected, labels=(am.PROTECTED_PATH_APPROVED_LABEL,)))
    )
    assert bot_approved.kind == "merge"

    owner_pr = decide(Snapshot(pr=ok_pr(is_bot_pr=False, protected_paths=protected)))
    assert owner_pr.kind == "merge"

    bot_item = {**ITEM_7, "user": {"login": "github-actions[bot]"}}
    auto_label_item = {**ITEM_7, "labels": [{"name": "automation"}]}
    owner_item = {**ITEM_7, "user": {"login": "jaxver"}}
    assert am._listed_state(REPO, bot_item).is_bot_pr is True
    assert am._listed_state(REPO, auto_label_item).is_bot_pr is True
    assert am._listed_state(REPO, owner_item).is_bot_pr is False

    routes = green_routes(files=(".github/workflows/ci.yml",))
    gh = FakeGh(
        {
            "api --paginate repos/o/r/pulls?": json.dumps([auto_label_item]),
            "api repos/o/r/pulls/7": json.dumps({"mergeable": True}),
            **routes,
        }
    )
    rec = _decide_main(routes, tmp_path, gh=gh)
    assert rec["action"] == "hold"
    assert am.PROTECTED_PATH_APPROVED_LABEL in rec["reason"]
