"""Heavy evidence inheritance across main-merges (owner mandate 2026-11-20).

A merge-conflict resolution that only absorbs main re-ran the full heavy tier
for content main's own gates already validated. When an earlier PR commit
carries a heavy-validation success status and every file changed since either
matches main's current blob (or is gone in both) or was changed by both sides
since their merge base (a conflict resolution), the green verdict transfers;
anything else fails closed to the normal re-dispatch flow.
"""
import json

from gh_batch_merge.heavy_admission import decide_release

REPO = "o/r"
PR = 7
HEAD = "a1b2c3d" + "0" * 33
CAND = "e4f5a6b" + "0" * 33
MAIN = "664abad" + "0" * 33
VG = "Validation Gates"


def wrun(run_id, workflow, *, event="pull_request", head=HEAD):
    return {
        "databaseId": run_id,
        "workflowName": workflow,
        "event": event,
        "status": "completed",
        "conclusion": "success",
        "headSha": head,
        "displayTitle": f"{workflow} {'heavy ' if event == 'workflow_dispatch' else ''}PR#{PR} {head[:7]}",
        "attempt": 1,
        "url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


def commit_ref(sha, tree_sha, parents=()):
    return {"sha": sha, "commit": {"tree": {"sha": tree_sha}}, "parents": [{"sha": p} for p in parents]}


def tree(tree_sha, blobs, *, truncated=False):
    entries = [{"path": path, "sha": blob, "type": "blob"} for path, blob in blobs.items()]
    return {"sha": tree_sha, "tree": entries, "truncated": truncated}


def status(state):
    return {"state": state, "statuses": [{"context": "heavy-validation", "state": state}]}


def scripted_runner(responses):
    """A gh runner answering each call with the first response whose needle is in the args."""
    calls = []

    def run(args):
        calls.append(" ".join(args))
        for needle, payload in responses:
            if needle in " ".join(args):
                return payload if isinstance(payload, str) else json.dumps(payload)
        raise AssertionError(f"unexpected gh call: {args}")

    run.calls = calls
    return run


HEAD_BLOBS = {"app/kept.py": "1111", "app/merged.py": "MAINBLOB"}
CAND_BLOBS = {"app/kept.py": "1111", "app/merged.py": "OLDBLOB"}
MAIN_BLOBS = {"app/merged.py": "MAINBLOB"}


def responses_for(*, head_blobs, cand_status="success", candidate_blobs=CAND_BLOBS):
    return [
        ("pulls/7/commits", [{"sha": CAND}, {"sha": HEAD}]),
        (f"commits/{CAND}/status", status(cand_status)),
        ("commits/664abad", commit_ref(MAIN, "TREEMAIN")),
        ("git/ref/heads/main", {"object": {"sha": MAIN}}),
        (f"commits/{CAND}", commit_ref(CAND, "TREECAND")),
        (f"commits/{HEAD}", commit_ref(HEAD, "TREEHEAD", parents=[CAND, MAIN])),
        ("git/trees/TREEHEAD", tree("TREEHEAD", head_blobs)),
        ("git/trees/TREECAND", tree("TREECAND", candidate_blobs)),
        ("git/trees/TREEMAIN", tree("TREEMAIN", MAIN_BLOBS)),
    ]


def test_merge_only_delta_inherits_the_previous_heavy_green():
    runner = scripted_runner(responses_for(head_blobs=HEAD_BLOBS))
    decision = decide_release(runner, REPO, _snap())
    assert decision.state == "success"
    assert decision.release and decision.dispatch == ()
    assert decision.description == "heavy evidence inherited from e4f5a6b: head only merges main onto it"


def test_older_main_commit_as_second_parent_still_inherits():
    """parents[1] behind the live main tip is reachable main; blobs anchor on the live tip."""
    newer_main = "7d3a1fc" + "0" * 33
    head_blobs = {"app/kept.py": "1111", "app/merged.py": "NEWMAINBLOB"}
    responses = [
        ("pulls/7/commits", [{"sha": CAND}, {"sha": HEAD}]),
        (f"commits/{HEAD}", commit_ref(HEAD, "TREEHEAD", parents=[CAND, MAIN])),
        ("git/ref/heads/main", {"object": {"sha": newer_main}}),
        ("compare/", {"status": "ahead"}),
        (f"commits/{CAND}/status", status("success")),
        (f"commits/{CAND}", commit_ref(CAND, "TREECAND")),
        (f"commits/{newer_main}", commit_ref(newer_main, "TREEMAIN")),
        ("git/trees/TREEHEAD", tree("TREEHEAD", head_blobs)),
        ("git/trees/TREECAND", tree("TREECAND", CAND_BLOBS)),
        ("git/trees/TREEMAIN", tree("TREEMAIN", {"app/merged.py": "NEWMAINBLOB"})),
    ]
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.state == "success" and decision.release


def test_resolution_with_behind_main_second_parent_inherits_the_previous_heavy_green():
    """A resolution head whose second parent is older than the live main tip is still an absorb."""
    newer_main = "7d3a1fc" + "0" * 33
    responses = [
        ("pulls/7/commits", [{"sha": CAND}, {"sha": HEAD}]),
        (f"commits/{HEAD}", commit_ref(HEAD, "TREEHEAD", parents=[CAND, MAIN])),
        ("git/ref/heads/main", {"object": {"sha": newer_main}}),
        (f"commits/{CAND}/status", status("success")),
        (f"commits/{CAND}", commit_ref(CAND, "TREECAND")),
        (f"commits/{newer_main}", commit_ref(newer_main, "TREEMAIN")),
        ("git/trees/TREEHEAD", tree("TREEHEAD", {"app/kept.py": "1111", "app/merged.py": "RESOLVED"})),
        ("git/trees/TREECAND", tree("TREECAND", CAND_BLOBS)),
        ("git/trees/TREEMAIN", tree("TREEMAIN", {"app/merged.py": "NEWMAINBLOB"})),
        (f"compare/{CAND}...{MAIN}", {"merge_base_commit": {"sha": BASE}}),
        (f"commits/{BASE}", commit_ref(BASE, "TREEBASE")),
        ("git/trees/TREEBASE", tree("TREEBASE", {"app/merged.py": "BASEBLOB"})),
        ("compare/", {"status": "ahead"}),
    ]
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.state == "success" and decision.release and decision.dispatch == ()
    assert decision.description == "heavy evidence inherited from e4f5a6b: head only merges main onto it"


def test_missing_merge_base_fails_closed_to_redispatch():
    """An unreadable merge base (empty merge_base_commit) reads every foreign path as one-sided."""
    responses = [
        (f"compare/{CAND}...{MAIN}", {}),
    ] + responses_for(head_blobs={"app/merged.py": "RESOLVED"})
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.description == "running"


def test_side_branch_second_parent_fails_closed_to_redispatch():
    """A diverged (unreachable) second parent is not main: fail closed (OCR 1540)."""
    side = "5ided00" + "0" * 32
    responses = [
        ("pulls/7/commits", [{"sha": CAND}, {"sha": HEAD}]),
        (f"commits/{HEAD}", commit_ref(HEAD, "TREEHEAD", parents=[CAND, side])),
        ("git/ref/heads/main", {"object": {"sha": MAIN}}),
        ("compare/", {"status": "diverged"}),
    ]
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)


BASE = "ba5e000" + "0" * 33


def base_responses(base_blobs):
    return [
        (f"compare/{CAND}...{MAIN}", {"merge_base_commit": {"sha": BASE}}),
        (f"commits/{BASE}", commit_ref(BASE, "TREEBASE")),
        ("git/trees/TREEBASE", tree("TREEBASE", base_blobs)),
    ]


def test_head_content_that_main_does_not_have_fails_closed_to_redispatch():
    responses = base_responses({"app/merged.py": "OLDBLOB"}) + responses_for(head_blobs={"app/merged.py": "NEWSHARD"})
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.state == "pending" and decision.release
    assert decision.dispatch == ("validation-gates.yml",)


def test_conflict_resolution_changed_by_both_sides_inherits_the_previous_heavy_green():
    responses = base_responses({"app/merged.py": "BASEBLOB"}) + responses_for(
        head_blobs={"app/kept.py": "1111", "app/merged.py": "RESOLVED"}
    )
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.state == "success" and decision.release and decision.dispatch == ()
    assert decision.description == "heavy evidence inherited from e4f5a6b: head only merges main onto it"


def test_resolution_of_a_path_the_pr_never_changed_fails_closed_to_redispatch():
    responses = base_responses({"app/merged.py": "OLDBLOB"}) + responses_for(
        head_blobs={"app/kept.py": "1111", "app/merged.py": "RESOLVED"}
    )
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.description == "running"


def test_resolution_of_a_path_main_never_changed_fails_closed_to_redispatch():
    responses = base_responses({"app/merged.py": "MAINBLOB"}) + responses_for(
        head_blobs={"app/kept.py": "1111", "app/merged.py": "RESOLVED"}
    )
    decision = decide_release(scripted_runner(responses), REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.description == "running"


def test_no_green_ancestor_fails_closed_to_redispatch():
    runner = scripted_runner(responses_for(head_blobs=HEAD_BLOBS, cand_status="pending"))
    decision = decide_release(runner, REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.description == "running"


def test_truncated_tree_fails_closed_to_redispatch():
    responses = responses_for(head_blobs=HEAD_BLOBS)
    responses = [
        (needle, dict(payload, truncated=True) if needle == "git/trees/TREEHEAD" else payload)
        for needle, payload in responses
    ]
    runner = scripted_runner(responses)
    decision = decide_release(runner, REPO, _snap())
    assert decision.dispatch == ("validation-gates.yml",)
    assert decision.description == "running"


def test_inheritance_not_attempted_when_the_head_has_its_own_dispatch():
    runs = [wrun(10, VG), wrun(20, VG, event="workflow_dispatch")]
    responses = [
        ("runs/20/attempts/1/jobs", json.dumps({"jobs": [
            {"name": "Focused aggregate", "status": "completed", "conclusion": "success",
             "run_id": 20, "run_attempt": 1},
        ]})),
        ("actions/runs/20", json.dumps({"run_attempt": 1})),
    ]
    runner = scripted_runner(responses)
    decision = decide_release(runner, REPO, _snap(runs=runs))
    assert not any("pulls/7/commits" in c for c in runner.calls)
    assert decision.state == "success"


def test_inheritance_off_by_default_keeps_the_zero_read_contract():
    from gh_batch_merge.heavy_admission import Snapshot
    bare = Snapshot(
        pr_number=PR,
        branch="feat/x",
        head_sha=HEAD,
        current_head_sha=HEAD,
        check_runs=[
            {"name": "Lint", "status": "completed", "conclusion": "success", "details_url": "", "html_url": ""},
            {"name": "Unit tests", "status": "completed", "conclusion": "success", "details_url": "", "html_url": ""},
        ],
        runs=[wrun(10, VG)],
        comments=[],
    )
    decision = decide_release(_null_runner_for_inherit(), REPO, bare)
    assert decision.dispatch == ("validation-gates.yml",)


def _null_runner_for_inherit():
    def run(args):
        raise AssertionError(f"unexpected gh call: {args}")
    return run


def _snap(runs=None):
    from gh_batch_merge.heavy_admission import Snapshot
    checks = [
        {"name": "Lint", "status": "completed", "conclusion": "success", "details_url": "", "html_url": ""},
        {"name": "Unit tests", "status": "completed", "conclusion": "success", "details_url": "", "html_url": ""},
    ]
    return Snapshot(
        pr_number=PR,
        branch="feat/x",
        head_sha=HEAD,
        current_head_sha=HEAD,
        check_runs=checks,
        runs=[wrun(10, VG)] if runs is None else runs,
        comments=[],
        inherit_heavy_evidence=True,
    )
