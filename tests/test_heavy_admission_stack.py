import json

import pytest

from gh_batch_merge import heavy_admission as ha
from gh_batch_merge.heavy_admission import Decision, evaluate_pr, stack_layer_decision, stack_release_blockers

REPO = "o/r"
LOWER_PR = 6
TOP_PR = 9
LOWER = "1111111" + "0" * 33
TOP = "2222222" + "0" * 33
VG = "Validation Gates"


def check(name, conclusion="success"):
    return {"name": name, "status": "completed", "conclusion": conclusion, "id": 1, "run_id": None}


class StackGh:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        line = " ".join(args)
        for prefix, reply in self.routes.items():
            if line.startswith(prefix):
                return reply
        return ""

    def posts(self):
        return [c for c in self.calls if "POST" in c]

    def dispatches(self):
        return [c for c in self.calls if c and c[0] == "workflow"]


def _pr_routes(number, head, *, green=True, statuses=()):
    from gh_batch_merge._scope import select_scope
    from gh_batch_merge._tier0 import expected_identities

    identities = expected_identities(select_scope(["docs/readme.md"], pull_request=True))
    owners = {identity["workflow"] for identity in identities}
    suites = {owner: 101 + index for index, owner in enumerate(sorted(owners))}
    checks = [{"id": 200 + i, "name": identity["name"], "status": "completed",
               "conclusion": "failure" if not green and i == 0 else "success",
               "head_sha": head, "check_suite": {"id": suites[identity["workflow"]]}}
              for i, identity in enumerate(identities)]
    workflow_runs = [{"id": suite, "check_suite_id": suite, "path": f".github/workflows/{owner}",
                      "event": "pull_request", "head_sha": head, "run_attempt": 1,
                      "pull_requests": [{"number": number}]} for owner, suite in suites.items()]
    return {
        f"api --paginate repos/{REPO}/issues/{number}/comments": json.dumps([]),
        f"pr view {number}": head + "\n",
        f"api --paginate repos/{REPO}/commits/{head}/check-runs": json.dumps(
            {"check_runs": checks}
        ),
        f"api --paginate repos/{REPO}/pulls/{number}/files": json.dumps([{"filename": "docs/readme.md"}]),
        f"api --paginate repos/{REPO}/actions/runs?head_sha={head}": json.dumps({"workflow_runs": workflow_runs}),
        f"api repos/{REPO}/commits/{head}/statuses": json.dumps(list(statuses)),
    }


def _pr(number, head):
    return {"number": number, "headRefName": f"b{number}", "headRefOid": head}


def test_lower_layer_mirrors_linear_top_state():
    d = stack_layer_decision(top_number=TOP_PR, top_state="success", linear=True)
    assert d == Decision("success", "via stack top #9")


def test_non_linear_layer_is_pending_not_linear():
    d = stack_layer_decision(top_number=TOP_PR, top_state="success", linear=False)
    assert d == Decision("pending", "stack not linear")


def test_linear_layer_waits_when_top_has_no_status():
    d = stack_layer_decision(top_number=TOP_PR, top_state=None, linear=True)
    assert d == Decision("pending", "waiting on stack top #9")


def test_top_blocked_by_layer_not_green_or_active_review():
    layers = [(LOWER_PR, False, False), (7, True, True), (8, True, False)]
    assert stack_release_blockers(layers) == ["#6 tier-0 not green", "#7 review run active"]


def test_all_layers_green_and_idle_do_not_block_top():
    assert stack_release_blockers([(LOWER_PR, True, False)]) == []


def test_mirror_kwarg_posts_top_state_and_never_dispatches():
    gh = StackGh(_pr_routes(LOWER_PR, LOWER))
    result = evaluate_pr(
        gh, REPO, _pr(LOWER_PR, LOWER), [],
        stack_mirror=Decision("success", "via stack top #9"),
    )
    assert result["state"] == "success"
    assert result["description"] == "via stack top #9"
    assert not gh.dispatches()
    assert gh.posts() == [
        [
            "api", "-X", "POST", f"repos/o/r/statuses/{LOWER}",
            "-f", "state=success", "-f", "context=heavy-validation", "-f", "description=via stack top #9",
        ]
    ]


def test_top_with_blocked_layer_is_held_without_dispatch():
    routes = _pr_routes(TOP_PR, TOP, statuses=())
    gh = StackGh(routes)
    result = evaluate_pr(
        gh, REPO, _pr(TOP_PR, TOP), [],
        stack_blockers=("#6 tier-0 not green",),
    )
    assert result["state"] == "pending"
    assert result["description"] == "held: stack layer #6 tier-0 not green"
    assert not gh.dispatches()
    assert gh.posts() == [
        [
            "api", "-X", "POST", f"repos/o/r/statuses/{TOP}",
            "-f", "state=pending", "-f", "context=heavy-validation",
            "-f", "description=held: stack layer #6 tier-0 not green",
        ]
    ]


def test_linear_layer_does_not_mirror_green_when_its_own_required_checks_fail():
    gh = StackGh(_pr_routes(LOWER_PR, LOWER, green=False))
    result = evaluate_pr(gh, REPO, _pr(LOWER_PR, LOWER), [],
                         stack_mirror=Decision("success", "via stack top #9"))
    assert result["state"] == "pending"
    assert not gh.dispatches()


def test_non_stack_evaluation_is_unchanged_without_kwargs():
    gh = StackGh(_pr_routes(TOP_PR, TOP))
    result = evaluate_pr(gh, REPO, _pr(TOP_PR, TOP), [])
    assert result["state"] == "success"


def test_stack_kwargs_reads_stack_objects_and_wires_top_and_layer():
    layer = _pr(LOWER_PR, LOWER)
    top = _pr(TOP_PR, TOP)
    routes = {
        **_pr_routes(LOWER_PR, LOWER),
        f"api repos/{REPO}/pulls/{LOWER_PR}": json.dumps({"stack": {"number": 3, "size": 2, "position": 1}}),
        f"api repos/{REPO}/pulls/{TOP_PR}": json.dumps({"stack": {"number": 3, "size": 2, "position": 2}}),
        f"api repos/{REPO}/commits/{TOP}/statuses": json.dumps([{"context": "heavy-validation", "state": "success", "description": ""}]),
        f"api repos/{REPO}/compare/{LOWER}...{TOP}": json.dumps({"status": "ahead"}),
    }
    gh = StackGh(routes)
    kwargs = ha.stack_kwargs(gh, REPO, [layer, top], [])
    assert kwargs[LOWER_PR]["stack_mirror"] == Decision("success", "via stack top #9")
    assert kwargs[TOP_PR]["stack_blockers"] == ()


def test_stack_kwargs_leaves_non_stack_prs_alone():
    gh = StackGh({})
    assert ha.stack_kwargs(gh, REPO, [_pr(TOP_PR, TOP)], []) == {}


@pytest.fixture(autouse=True)
def _allow_standalone_heavy_in_legacy_tests(monkeypatch):
    monkeypatch.setenv("HEAVY_REQUIRE_BATCH", "off")
