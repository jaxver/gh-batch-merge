from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gh_batch_merge import user_batch as ub

REPO = "example/demo-repo"

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ts(offset_minutes: int = 0) -> datetime:
    return datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=offset_minutes)


def _entry(branch: str, offset_minutes: int = 0) -> ub.DockEntry:
    return ub.DockEntry(
        branch=branch,
        sha="a" * 40,
        title=f"feat: {branch}",
        enqueued_at=_ts(offset_minutes).isoformat(),
    )

def _review_rollup() -> list[dict]:
    return [
        {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ]


def test_rule_b_waits_when_below_threshold_and_within_window() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        dock=[_entry("feat/a", 0), _entry("feat/b", 5)],
    )
    decision = ub.evaluate_rule_b(state, now=_ts(15))
    assert decision.should_sail is False
    assert "2/4 branches" in decision.reason
    assert "15.0m left" in decision.reason


def test_sailed_run_cancellation_uses_graphql_gate_before_rest_calls(tmp_path: Path) -> None:
    repo = "example/demo-repo"
    head = "b" * 40
    calls: list[list[str]] = []
    graphql = {"data": {"repository": {"pullRequest": {
        "state": "OPEN",
        "headRefOid": head,
        "labels": {"nodes": [{"name": "batch-sailed"}]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {"__typename": "CheckRun", "status": "QUEUED"}
        ]}}}}]},
    }}}}

    def run(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        cmd = args[1:]
        calls.append(cmd)
        if cmd[:2] == ["repo", "view"]:
            return 0, f"{repo}\n", ""
        if cmd[:2] == ["api", "graphql"]:
            return 0, json.dumps(graphql), ""
        if cmd[-1] == f"repos/{repo}/actions/runs?head_sha={head}&per_page=100":
            return 0, json.dumps({"workflow_runs": [
                {
                    "id": 301,
                    "event": "pull_request",
                    "status": "queued",
                    "repository": {"full_name": repo},
                    "pull_requests": [{"number": 71, "url": f"https://api.github.com/repos/{repo}/pulls/71"}],
                },
                {"id": 302, "event": "push", "status": "queued"},
            ]}), ""
        if cmd[:3] == ["api", "-X", "POST"]:
            return 0, "", ""
        raise AssertionError(cmd)

    ub._cancel_sailed_runs([71], tmp_path, run)

    assert calls[0] == ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    assert calls[1][:2] == ["api", "graphql"]
    assert calls[2] == ["api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"]
    assert calls[3] == ["api", "-X", "POST", f"repos/{repo}/actions/runs/301/cancel"]


def test_sailed_run_cancellation_makes_no_rest_call_without_active_checks(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    graphql = {"data": {"repository": {"pullRequest": {
        "state": "OPEN",
        "headRefOid": "c" * 40,
        "labels": {"nodes": [{"name": "batch-sailed"}]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {"__typename": "CheckRun", "status": "COMPLETED"}
        ]}}}}]},
    }}}}

    def run(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        cmd = args[1:]
        calls.append(cmd)
        if cmd[:2] == ["repo", "view"]:
            return 0, "example/demo-repo\n", ""
        return 0, json.dumps(graphql), ""

    ub._cancel_sailed_runs([72], tmp_path, run)

    assert len(calls) == 2
    assert calls[0][:2] == ["repo", "view"]
    assert calls[1][:2] == ["api", "graphql"]


def test_open_sailed_cancellation_uses_checkout_repo_and_never_touches_upstream(tmp_path: Path) -> None:
    fork_repo = "contributor/demo-repo"
    head = "f" * 40
    calls: list[list[str]] = []
    graphql = {"data": {"repository": {"pullRequest": {
        "state": "OPEN",
        "headRefOid": head,
        "labels": {"nodes": [{"name": "batch-sailed"}]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {"__typename": "CheckRun", "status": "IN_PROGRESS"}
        ]}}}}]},
    }}}}

    def run(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        cmd = args[1:]
        calls.append(cmd)
        if cmd[:2] == ["repo", "view"]:
            return 0, f"{fork_repo}\n", ""
        if cmd[:2] == ["pr", "list"]:
            return 0, json.dumps([{"number": 71, "labels": [{"name": "batch-sailed"}]}]), ""
        if cmd[:2] == ["api", "graphql"]:
            return 0, json.dumps(graphql), ""
        if cmd[-1] == f"repos/{fork_repo}/actions/runs?head_sha={head}&per_page=100":
            return 0, json.dumps({"workflow_runs": [
                {
                    "id": 401,
                    "event": "pull_request",
                    "status": "in_progress",
                    "repository": {"full_name": fork_repo},
                    "pull_requests": [{"number": 71, "url": f"https://api.github.com/repos/{fork_repo}/pulls/71"}],
                }
            ]}), ""
        if cmd[:3] == ["api", "-X", "POST"]:
            return 0, "", ""
        raise AssertionError(cmd)

    ub._cancel_open_sailed_runs(tmp_path, run)

    assert ["pr", "list", "--repo", fork_repo, "--state", "open", "--limit", "100", "--json", "number,labels"] in calls
    assert ["api", "-X", "POST", f"repos/{fork_repo}/actions/runs/401/cancel"] in calls
    assert not any("example/demo-repo" in " ".join(call) for call in calls)


def test_open_sailed_cancellation_stops_when_repo_cannot_be_verified(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        cmd = args[1:]
        calls.append(cmd)
        return 1, "", "not a git repository"

    ub._cancel_open_sailed_runs(tmp_path, run)
    ub._cancel_sailed_runs([71], tmp_path, run)

    assert calls == [
        ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
    ]


def test_rule_b_sails_at_branch_threshold() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        dock=[_entry(f"feat/{i}", i) for i in range(4)],
    )
    decision = ub.evaluate_rule_b(state, now=_ts(20))
    assert decision.should_sail is True
    assert "4/4 branches" in decision.reason


def test_rule_b_holds_the_sail_grace_window_for_a_fresh_branch() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        dock=[_entry(f"feat/{i}", i) for i in range(4)],
    )
    decision = ub.evaluate_rule_b(state, now=_ts(10))
    assert decision.should_sail is False
    assert "grace window" in decision.reason
    assert decision.dock_count == 4


def test_rule_b_sails_after_the_grace_window_even_when_the_oldest_branch_is_young() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        dock=[ub.DockEntry(branch="feat/all-new", sha="a" * 40, title="feat: all-new", enqueued_at=_ts(0).isoformat())],
    )
    state.max_branches = 1
    decision = ub.evaluate_rule_b(state, now=_ts(11))
    assert decision.should_sail is True
    assert "grace elapsed" in decision.reason


def test_rule_b_sails_when_window_elapsed() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        dock=[_entry("feat/a", 0)],
    )
    decision = ub.evaluate_rule_b(state, now=_ts(31))
    assert decision.should_sail is True
    assert "dock window elapsed" in decision.reason


def test_rule_b_holds_while_active_batch_pr_is_open() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=4,
        window_minutes=30,
        active_batch=ub.ActiveBatch(
            branch="batch/jaxver-20261201-080000",
            pr_number=150,
            pr_url="https://github.com/owner/repo/pull/150",
            opened_at=_ts(0).isoformat(),
            members=[_entry("feat/0", 0)],
        ),
        dock=[_entry(f"feat/{i}", i) for i in range(1, 6)],
    )
    decision = ub.evaluate_rule_b(state, now=_ts(5), force=False)
    assert decision.should_sail is False
    assert "wait on dock" in decision.reason
    assert decision.join_active is False

    forced = ub.evaluate_rule_b(state, now=_ts(5), force=True)
    assert forced.should_sail is False
    assert forced.join_active is False

    elapsed = ub.evaluate_rule_b(state, now=_ts(60), force=False)
    assert elapsed.should_sail is False
    assert elapsed.join_active is False
    assert "PR #150" in elapsed.reason


def test_refresh_clears_merged_active_batch_and_allows_next_sail() -> None:
    state = ub.BatchState(
        user="jaxver",
        max_branches=2,
        window_minutes=30,
        active_batch=ub.ActiveBatch(
            branch="batch/jaxver-1",
            pr_number=150,
            pr_url="https://github.com/owner/repo/pull/150",
            opened_at=_ts(0).isoformat(),
        ),
        dock=[_entry("feat/a", 5), _entry("feat/b", 10)],
    )

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        return 0, json.dumps({"state": "MERGED", "mergedAt": _ts(25).isoformat(), "url": "https://example/150"}), ""

    result = ub.sail_batch(state, repo_root=REPO_ROOT, dry_run=True, now=_ts(25), run=fake_run)
    assert state.active_batch is None
    assert result["dry_run"] is True
    assert len(result["planned_members"]) == 2


def test_enqueue_updates_existing_branch_and_rejects_base() -> None:
    state = ub.BatchState(user="jaxver", base="main")

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "rev-parse" in cmd and "--verify" in cmd:
            return 0, "b" * 40 + "\n", ""
        if "log" in cmd:
            return 0, "feat: test branch\n", ""
        return 0, "feat/x\n", ""

    first = ub.enqueue_branch(state, repo_root=REPO_ROOT, branch="feat/x", now=_ts(0), run=fake_run)
    second = ub.enqueue_branch(state, repo_root=REPO_ROOT, branch="feat/x", title="updated", now=_ts(5), run=fake_run)
    assert len(state.dock) == 1
    assert first is second
    assert second.title == "updated"

    with pytest.raises(ValueError, match="refusing to enqueue"):
        ub.enqueue_branch(state, repo_root=REPO_ROOT, branch="main", run=fake_run)


def test_agent_cli_batch_status_json(tmp_path: Path) -> None:
    state_file = tmp_path / "batch.json"
    gh_log = tmp_path / "gh.log"
    fake_gh = tmp_path / "bin" / "gh"
    fake_gh.parent.mkdir()
    fake_gh.write_text(f"#!/bin/sh\necho \"$*\" >> '{gh_log}'\ncase \"$*\" in \"repo view\"*) echo '{REPO}';; *) echo '[]';; esac\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    proc = subprocess.run(
        [sys.executable, "-m", "gh_batch_merge.cli", "batch", "--state-file", str(state_file), "--user", "jaxver", "--json", "status"],
        cwd=str(tmp_path),
        env={**os.environ, "PATH": f"{fake_gh.parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert gh_log.read_text(encoding="utf-8").splitlines() == [
        "repo view --json nameWithOwner --jq .nameWithOwner",
        "pr list --state open --limit 100 --json number,headRefName,headRefOid,baseRefName,labels,statusCheckRollup,comments,reviewDecision",
    ]
    payload = json.loads(proc.stdout)
    assert payload["user"] == "jaxver"
    assert payload["active_batch"] is None
    assert payload["label_drift"] == []
    assert "label_fixes" not in payload
    assert payload["decision"]["should_sail"] is False
    assert payload["decision"]["max_branches"] == 4
    assert payload["decision"]["window_minutes"] == 30


def test_default_run_bounds_every_command_with_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=REPO + "\n", stderr="")
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(ub.subprocess, "run", fake_run)

    assert ub._default_run(["git", "status"]) == (0, "ok", "")
    assert seen["timeout"] == ub.COMMAND_TIMEOUT_SECONDS
    assert ub.COMMAND_TIMEOUT_SECONDS >= 900


def test_merge_subjects_pass_the_conventional_commit_gate() -> None:
    import re
    subject_re = re.compile(r"^(?:feat|fix|chore|ci|docs|refactor|test|perf|build)\([a-z0-9._/-]+\): \S")

    long_branch = "factory/" + "x" * 200
    for subject in (
        ub.merge_subject("fix/a", "a" * 40),
        ub.merge_subject(long_branch, "b" * 40),
        ub.merge_subject("fix/a", "a" * 40, "fix-forward merge"),
    ):
        assert subject_re.match(subject)
        assert len(subject) <= 100


@pytest.mark.parametrize(
    "paths",
    [["src/pkg/batch.py"], ["docs/TESTING.md"], ["src/ui/View.ts", "src/pkg/a.py"]],
)
def test_batch_pr_body_passes_the_body_lint_for_any_member_paths(paths: list[str]) -> None:
    body = ub.render_batch_pr_body("batch/jaxver-1", [_entry("feat/a")], "main", paths)
    assert "feat/a" in body


def test_batch_pr_body_cites_the_domain_rules_its_members_cite() -> None:
    texts = [
        "Domain rules: the split moves writes governed by DR-ALPHA-LIMIT and DR-BETA-ADJUST.",
        "Refs DR-ALPHA-LIMIT again, and DR-GAMMA-OPTION; not a rule: DR-1 or ADR-0100",
    ]

    rules = ub.cited_domain_rules(texts)
    body = ub.render_batch_pr_body("batch/jaxver-1", [_entry("feat/a")], "main", ["src/pkg/a.py"], domain_rules=rules)

    assert rules == ["DR-ALPHA-LIMIT", "DR-BETA-ADJUST", "DR-GAMMA-OPTION"]
    assert "Domain rules cited by the member branches: DR-ALPHA-LIMIT, DR-BETA-ADJUST, DR-GAMMA-OPTION." in body


def test_batch_pr_body_without_member_domain_rules_has_no_domain_rule_line() -> None:
    body = ub.render_batch_pr_body("batch/jaxver-1", [_entry("feat/a")], "main", ["src/pkg/a.py"])

    assert "Domain rules cited" not in body


def test_guardrail_evidence_lines_extracts_strips_bullets_and_deduplicates() -> None:
    texts = [
        "\n".join([
            "## Decisions",
            "- no-api-change: docstring cleanup only",
            "* ADR: docs/adr/0012-data-compat-exception.md",
            "  - Architecture: verified boundary owner",
            "Add a 'no-api-change: <reason>' line to the PR body.",
            "  Remediation: add ADR: docs/adr/0001.md",
            "### ADR: heading should be skipped",
        ]),
        "\n".join([
            "no-api-change: docstring cleanup only",
            "adr reviewed for persisted data exception",
            "* Architecture approval recorded in #199",
        ]),
    ]

    assert ub.guardrail_evidence_lines(texts) == [
        "no-api-change: docstring cleanup only",
        "ADR: docs/adr/0012-data-compat-exception.md",
        "Architecture: verified boundary owner",
        "adr reviewed for persisted data exception",
        "Architecture approval recorded in #199",
    ]


def test_batch_pr_body_propagates_guardrail_evidence_and_passes_lint() -> None:
    from gh_batch_merge import _pr_body as pr_body_lint

    paths = [
        "src/app/models.py",
        "docs/adr/0012-data-compat-exception.md",
    ]
    evidence = ub.guardrail_evidence_lines([
        "- no-api-change: verified via regen.py --check\n",
        "* ADR: docs/adr/0012-data-compat-exception.md\n",
    ])
    body = ub.render_batch_pr_body(
        "batch/jaxver-1",
        [_entry("feat/a")],
        "main",
        paths,
        domain_rules=["DR-ALPHA-LIMIT"],
        guardrail_evidence=evidence,
    )

    lines = body.splitlines()
    dr_idx = next(i for i, ln in enumerate(lines) if "Domain rules cited by the member branches:" in ln)
    assert lines[dr_idx + 1] == "- no-api-change: verified via regen.py --check"
    assert lines[dr_idx + 2] == "- ADR: docs/adr/0012-data-compat-exception.md"
    assert pr_body_lint.lint(body, paths) == []


def test_sail_puts_member_guardrail_evidence_in_the_batch_pr_body(tmp_path: Path) -> None:
    created: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 198, "body": "- ADR: docs/adr/0012-data-compat-exception.md\n"}]), ""
        if "log" in cmd:
            return 0, "refactor: model\n\nno-api-change: helper rename only\n", ""
        if "diff" in cmd:
            return 0, "src/app/models.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/model")])
    ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    body = created[0]
    assert "- no-api-change: helper rename only" in body
    assert "- ADR: docs/adr/0012-data-compat-exception.md" in body


def test_join_and_fix_forward_append_missing_guardrail_evidence(tmp_path: Path) -> None:
    join_edits: list[str] = []
    initial_body = ub.render_batch_pr_body(
        "batch/jaxver-x",
        [_entry("feat/a")],
        "main",
        [],
        [666],
        {},
        guardrail_evidence=["no-api-change: already here"],
    )
    join_run = _batch_pr_runner(
        initial_body,
        "- no-api-change: already here\n* ADR: docs/adr/0012-data-compat-exception.md\n",
        "",
        join_edits,
    )
    ub._join_active_batch(_active_state(), repo_root=tmp_path, now=_ts(5), run=join_run)
    assert len(join_edits) == 1
    assert join_edits[0].count("no-api-change: already here") == 1
    assert "- ADR: docs/adr/0012-data-compat-exception.md" in join_edits[0]
    assert join_edits[0].index("ADR: docs/adr/0012") < join_edits[0].index("## Affected behaviour")

    ff_edits: list[str] = []
    def ff_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:2] == ["git", "-C"] and "rev-parse" in cmd:
            return 0, "b" * 40, ""
        return _batch_pr_runner(initial_body, "", "fix: schema\n\nno-api-change: ff fix only\n", ff_edits)(cmd, cwd)

    ub.fix_forward(_active_state(), repo_root=tmp_path, branch="fix/ff", run=ff_run)
    assert len(ff_edits) == 1
    assert "- no-api-change: ff fix only" in ff_edits[0]
    assert ff_edits[0].index("no-api-change: ff fix only") < ff_edits[0].index("## Affected behaviour")


def test_guardrail_evidence_lines_skips_lines_the_body_lint_rejects() -> None:
    texts = ["ADR: TBD\nArchitecture: TODO write this\nADR: <fill in reference>\nno-api-change: helper rename only\n"]
    assert ub.guardrail_evidence_lines(texts) == ["no-api-change: helper rename only"]


def test_extend_batch_pr_closes_appends_decisions_section_and_closes_when_heading_is_missing(tmp_path: Path) -> None:
    edits: list[str] = []
    run = _batch_pr_runner("## What changed\n\nSomething\n", "", "", edits)
    texts = ["no-api-change: helper rename only\nCloses #77\n"]
    assert ub.extend_batch_pr_closes(9, texts, tmp_path, run) == ""
    assert edits == ["## What changed\n\nSomething\n\n## Decisions\n\n- no-api-change: helper rename only\nCloses #77\n"]


def test_sail_lints_the_body_before_it_pushes_the_batch_branch(tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        commands.append(list(cmd))
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/a")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    pushes = [i for i, c in enumerate(commands) if "push" in c]
    diffs = [i for i, c in enumerate(commands) if "diff" in c]
    assert diffs and pushes and diffs[0] < pushes[0]
    merges = [c for c in commands if "merge" in c and "-m" in c]
    assert merges and merges[0][merges[0].index("-m") + 1].startswith("chore(batch): merge feat/a")


def test_closing_issues_reads_keywords_from_commits_and_pr_bodies() -> None:
    assert ub.closing_issues(["Closes #107\n", "fix(ci): x\n\nFixes #172, resolves #5", "see #99"]) == [5, 107, 172]


def test_sail_rejects_a_no_independent_diff_batch_replay_of_203(tmp_path: Path) -> None:
    pushed, created = [], []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd:
            pushed.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(list(cmd))
        if "diff" in cmd:
            return 0, "", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("fix/loader-allowlist")])
    with pytest.raises(RuntimeError, match="no independent diff"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert pushed == [] and created == []
    assert [m.branch for m in state.dock] == ["fix/loader-allowlist"]
    assert state.active_batch is None


def test_sail_keeps_genuine_member_changes_when_a_batch_has_an_independent_diff(tmp_path: Path) -> None:
    pushed, created = [], []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd:
            pushed.append(list(cmd))
        if "rev-parse" in cmd and cmd[-1] == "origin/fix/check-failure-exit^{commit}":
            return 0, "b" * 40 + "\n", ""
        if "rev-parse" in cmd and cmd[-1] == "origin/feat/genuine^{commit}":
            return 0, "c" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            branch = cmd[cmd.index("--head") + 1] if "--head" in cmd else ""
            head = {"fix/check-failure-exit": "b" * 40, "feat/genuine": "c" * 40}.get(branch, "a" * 40)
            return 0, json.dumps([{"number": 174, "body": "", **_live_pr(head)}]), ""
        if "log" in cmd:
            return 0, "fix(ci): genuine\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(list(cmd))
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/genuine")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    assert [m["branch"] for m in result["included"]] == ["feat/genuine"]
    assert result["reconciled"] == []
    assert pushed and created
    assert state.active_batch is not None and [m.branch for m in state.active_batch.members] == ["feat/genuine"]


def test_sail_reconciles_already_landed_members_and_preserves_genuine_members(tmp_path: Path) -> None:
    created: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "merge" in cmd and "--abort" not in cmd and cmd[-1] == "b" * 40:
            return 0, "Already up to date.\n", ""
        if "rev-parse" in cmd and cmd[-1] == "origin/fix/check-failure-exit^{commit}":
            return 0, "b" * 40 + "\n", ""
        if "rev-parse" in cmd and cmd[-1] == "origin/feat/genuine^{commit}":
            return 0, "c" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            branch = cmd[cmd.index("--head") + 1] if "--head" in cmd else ""
            head = {"fix/check-failure-exit": "b" * 40, "feat/genuine": "c" * 40}.get(branch, "a" * 40)
            return 0, json.dumps([{"number": 174, "body": "", **_live_pr(head)}]), ""
        if "log" in cmd:
            return 0, "fix(ci): genuine\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    landed = _entry("fix/check-failure-exit")
    landed.sha = "b" * 40
    genuine = _entry("feat/genuine")
    genuine.sha = "c" * 40
    state = ub.BatchState(user="jaxver", max_branches=2, dock=[landed, genuine])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    assert [m["branch"] for m in result["included"]] == ["feat/genuine"]
    assert [m["branch"] for m in result["reconciled"]] == ["fix/check-failure-exit"]
    assert state.dock == []
    assert [m.branch for m in state.active_batch.members] == ["feat/genuine"]
    assert created and "fix/check-failure-exit" not in created[0]


def test_sail_reconciles_all_already_landed_members_without_push_or_pr(tmp_path: Path) -> None:
    pushed, created = [], []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            return 0, json.dumps([{"number": 42, "state": "CLOSED", "headRefOid": "a" * 40, "baseRefName": "main", "labels": []}]), ""
        if "merge" in cmd and "--abort" not in cmd:
            return 0, "Already up to date.\n", ""
        if "push" in cmd:
            pushed.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("fix/check-failure-exit")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is False
    assert [m["branch"] for m in result["reconciled"]] == ["fix/check-failure-exit"]
    assert state.dock == [] and state.active_batch is None
    assert pushed == [] and created == []


def test_join_reconciles_an_already_landed_member_without_adding_it(tmp_path: Path) -> None:
    edits: list[str] = []
    body = ub.render_batch_pr_body("batch/jaxver-x", [_entry("feat/a")], "main", [], [666], {})

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "merge" in cmd and "--abort" not in cmd and cmd[-1] == "b" * 40:
            return 0, "Already up to date.\n", ""
        if "rev-parse" in cmd and cmd[-1] == "origin/feat/genuine^{commit}":
            return 0, "c" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd and cmd[cmd.index("--head") + 1] == "feat/genuine":
            return 0, json.dumps([{"number": 31, "body": "Closes #179\n", **_live_pr("c" * 40)}]), ""
        return _batch_pr_runner(body, "Closes #179\n", "chore: x\n", edits)(cmd, cwd)

    state = _active_state()
    landed = _entry("feat/landed")
    landed.sha = "b" * 40
    genuine = _entry("feat/genuine")
    genuine.sha = "c" * 40
    state.dock = [landed, genuine]
    result = ub._join_active_batch(state, repo_root=tmp_path, now=_ts(5), run=fake_run)
    assert result["joined"] is True
    assert [m["branch"] for m in result["included"]] == ["feat/genuine"]
    assert [m["branch"] for m in result["reconciled"]] == ["feat/landed"]
    assert [m.branch for m in state.active_batch.members] == ["feat/a", "feat/genuine"]
    assert state.dock == []


def test_sail_puts_member_issues_and_prs_in_the_batch_pr_body(tmp_path: Path) -> None:
    created: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 174, "body": "Closes #107\n", **_live_pr("c" * 40)}]), ""
        if "rev-parse" in cmd:
            return 0, "c" * 40 + "\n", ""
        if "log" in cmd:
            return 0, "fix(ci): y\n\nFixes #172\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/item-107")])
    ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    body = created[0]
    assert "Closes #107" in body and "Closes #172" in body
    assert "(#174)" in body


def test_sail_reads_closing_refs_from_a_closed_member_pr(tmp_path: Path) -> None:
    created: list[str] = []
    queries: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            queries.append(cmd)
            return 0, json.dumps([{"number": 174, "body": "Closes #107\n", "state": "CLOSED"}]), ""
        if "log" in cmd:
            return 0, "fix(ci): y\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            created.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/item-107")])
    ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert any(q[:2] == ["gh", "pr"] and "all" in q for q in queries)
    assert "Closes #107" in created[0]


def _live_pr(head: str) -> dict:
    return {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": head, "labels": [], "comments": [], "statusCheckRollup": _review_rollup()}


def _batch_pr_runner(initial_body: str, member_body: str, log_text: str, edits: list[str]):
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "view"] and "body" in cmd:
            return 0, initial_body, ""
        if cmd[:3] == ["gh", "pr", "edit"] and "--body-file" in cmd:
            edits.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return 0, "", ""
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, "b" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 31, "body": member_body, **_live_pr("b" * 40)}]), ""
        if "log" in cmd:
            return 0, log_text, ""
        return 0, "", ""

    return fake_run


def _active_state() -> ub.BatchState:
    return ub.BatchState(
        user="jaxver",
        dock=[_entry("chore/security-b608")],
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at=_ts(0).isoformat(), members=[_entry("feat/a")]),
    )


def test_a_branch_joining_an_open_batch_adds_its_closing_refs_to_the_batch_pr(tmp_path: Path) -> None:
    edits: list[str] = []
    body = ub.render_batch_pr_body("batch/jaxver-x", [_entry("feat/a")], "main", [], [666], {})
    fake_run = _batch_pr_runner(body, "Closes #179\nCloses #180\n", "chore: x (refs #181)\n", edits)
    result = ub._join_active_batch(_active_state(), repo_root=tmp_path, now=_ts(5), run=fake_run)
    assert result["closes_error"] == ""
    assert len(edits) == 1
    assert {"Closes #666", "Closes #179", "Closes #180"} <= set(edits[0].splitlines())
    assert "#181" not in edits[0]
    assert ub.closing_issues([edits[0]]) == [179, 180, 666]


def test_a_joining_branch_replaces_the_no_refs_placeholder(tmp_path: Path) -> None:
    edits: list[str] = []
    body = ub.render_batch_pr_body("batch/jaxver-x", [_entry("feat/a")], "main", [], [], {})
    assert ub.NO_CLOSING_REFS in body
    fake_run = _batch_pr_runner(body, "Fixes #7\n", "", edits)
    ub._join_active_batch(_active_state(), repo_root=tmp_path, now=_ts(5), run=fake_run)
    assert ub.NO_CLOSING_REFS not in edits[0]
    assert "Closes #7" in edits[0].splitlines()


def test_a_join_that_adds_no_new_closing_ref_leaves_the_batch_pr_body_alone(tmp_path: Path) -> None:
    edits: list[str] = []
    body = ub.render_batch_pr_body("batch/jaxver-x", [_entry("feat/a")], "main", [], [7], {})
    fake_run = _batch_pr_runner(body, "Closes #7\n", "", edits)
    ub._join_active_batch(_active_state(), repo_root=tmp_path, now=_ts(5), run=fake_run)
    assert edits == []


def test_a_fix_forward_adds_its_closing_refs_to_the_batch_pr(tmp_path: Path) -> None:
    edits: list[str] = []
    state = _active_state()
    body = ub.render_batch_pr_body("batch/jaxver-x", [_entry("feat/a")], "main", [], [666], {})

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:2] == ["git", "-C"] and "rev-parse" in cmd:
            return 0, "b" * 40, ""
        return _batch_pr_runner(body, "", "fix(ci): y\n\nFixes #185\n", edits)(cmd, cwd)

    result = ub.fix_forward(state, repo_root=tmp_path, branch="fix/ff", run=fake_run)
    assert result["closes_error"] == ""
    assert ub.closing_issues([edits[0]]) == [185, 666]


def test_sail_labels_the_batch_pr(tmp_path: Path) -> None:
    cmds: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        cmds.append(cmd)
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, "a" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 174, "body": "", **_live_pr("a" * 40)}]), ""
        if "log" in cmd:
            return 0, "fix(ci): y\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            return 0, "https://github.com/o/r/pull/9\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/item-107")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["label_error"] == ""
    assert ["gh", "pr", "edit", "9", "--add-label", ub.LABEL_BATCH] in cmds


def test_sail_reports_a_failed_batch_pr_label(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, "a" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 174, "body": "", **_live_pr("a" * 40)}]), ""
        if "log" in cmd:
            return 0, "fix(ci): y\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if cmd[:3] == ["gh", "pr", "create"]:
            return 0, "https://github.com/o/r/pull/9\n", ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 1, "", "label not found\n"
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/item-107")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert "label not found" in result["label_error"]


def test_pr_number_for_branch_strips_the_origin_prefix(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(cmd)
        return 0, json.dumps([{"number": 160}]), ""

    assert ub._pr_number_for_branch("origin/feat/item-140", tmp_path, fake_run) == 160
    assert seen[0][list(seen[0]).index("--head") + 1] == "feat/item-140"


def test_reconcile_labels_adds_missing_and_removes_stale(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(cmd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"labels": []}), ""
        if cmd[:4] == ["gh", "pr", "view", "160"]:
            return 0, json.dumps({"labels": [{"name": ub.LABEL_QUEUED}]}), ""
        if cmd[:3] == ["gh", "pr", "list"] and ub.LABEL_SAILED in cmd:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 160}, {"number": 174}]), ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[]),
        dock=[_entry("feat/item-107"), _entry("feat/item-140")],
    )

    def number_lookup(branch: str, repo_root: Path, run) -> tuple[int | None, bool]:
        return (174 if "107" in branch else 160), True

    original = ub._lookup_pr_number
    ub._lookup_pr_number = number_lookup
    try:
        fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    finally:
        ub._lookup_pr_number = original
    assert ["gh", "pr", "edit", "9", "--add-label", ub.LABEL_BATCH] in seen
    assert ["gh", "pr", "edit", "174", "--add-label", ub.LABEL_QUEUED] in seen
    assert ["gh", "pr", "edit", "174", "--remove-label", ub.LABEL_QUEUED] not in seen
    assert ["gh", "pr", "edit", "160", "--remove-label", ub.LABEL_QUEUED] not in seen
    assert len(fixes) == 2


def test_reconcile_labels_removes_the_label_from_a_pr_no_longer_docked(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and ub.LABEL_SAILED in cmd:
            return 0, "[]", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 146}]), ""
        if cmd[:4] == ["gh", "pr", "view", "146"]:
            return 0, json.dumps({"labels": [{"name": ub.LABEL_QUEUED}]}), ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver")
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    assert fixes == ["removed batch-queued from #146"]


def test_reconcile_labels_transitions_active_batch_members_to_batch_sailed(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(cmd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"labels": [{"name": ub.LABEL_BATCH}]}), ""
        if cmd[:4] == ["gh", "pr", "view", "160"]:
            return 0, json.dumps({"headRefOid": "a" * 40, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": _review_rollup(), "comments": []}), ""
        if cmd[:3] == ["gh", "pr", "list"] and ub.LABEL_QUEUED in cmd:
            return 0, json.dumps([{"number": 160}]), ""
        if cmd[:3] == ["gh", "pr", "list"] and ub.LABEL_SAILED in cmd:
            return 0, "[]", ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="feat/item-140", sha="a" * 40, title="feat: feat/item-140", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=160, base="main", sha="a" * 40, review_head="a" * 40))]),
    )
    original = ub._lookup_pr_number
    ub._lookup_pr_number = lambda branch, repo_root, run: (160, True)
    try:
        fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    finally:
        ub._lookup_pr_number = original
    assert ["gh", "pr", "edit", "160", "--add-label", ub.LABEL_SAILED] in seen
    assert ["gh", "pr", "edit", "160", "--remove-label", ub.LABEL_QUEUED] in seen
    assert "added batch-sailed to #160" in fixes


def test_reconcile_labels_refuses_batch_sailed_when_member_revision_changed(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    tip = "d8b9ef316acf485217e8da6c1f57b1046000f94e"
    edits: list[list[str]] = []
    snapshot = [{"number": 205, "headRefName": "fix/104-queue-routing", "headRefOid": tip, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": _review_rollup(), "comments": []}]

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(snapshot), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=pinned, review_head=pinned))]),
    )
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    assert fixes == ["refusing batch-sailed for #205: member revision changed after review (pinned ec0368afa9, PR head d8b9ef316a)"]
    assert edits == []


def test_reconcile_labels_refuses_batch_sailed_when_review_evidence_is_missing_or_rejected(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    edits: list[list[str]] = []

    def run_with(item: dict):
        def fake_run(cmd, cwd):
            if cmd[:3] == ["gh", "repo", "view"]:
                return 0, REPO + "\n", ""
            if cmd[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps([item]), ""
            if cmd[:3] == ["gh", "pr", "edit"]:
                edits.append(list(cmd))
            return 0, "", ""
        return fake_run

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=pinned, review_head=pinned))]),
    )
    missing = {"number": 205, "headRefName": "fix/104-queue-routing", "headRefOid": pinned, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": [], "comments": []}
    assert ub.reconcile_labels(state, repo_root=tmp_path, run=run_with(missing)) == ["refusing batch-sailed for #205: no checks reported"]
    rejected = {"number": 205, "headRefName": "fix/104-queue-routing", "headRefOid": pinned, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": _review_rollup(), "comments": [{"author": {"login": "github-actions"}, "body": f"# [agent-pr-repair]\n(head {pinned})\n<!-- repair-report-hold head={pinned[:7]} -->"}]}
    assert ub.reconcile_labels(state, repo_root=tmp_path, run=run_with(rejected)) == ["refusing batch-sailed for #205: repair report hold"]
    assert edits == []


def test_refresh_active_batch_closes_member_prs_when_merged(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(cmd)
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u"}), ""
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return 0, json.dumps({"headRefOid": "a" * 40, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _review_rollup(), "comments": []}), ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="fix/a", sha="a" * 40, title="feat: fix/a", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=42, base="main", sha="a" * 40, review_head="a" * 40))]),
    )
    original = ub._pr_number_for_branch
    ub._pr_number_for_branch = lambda branch, repo_root, run: 42
    try:
        pr_state = ub.refresh_active_batch(state, repo_root=tmp_path, run=fake_run)
    finally:
        ub._pr_number_for_branch = original
    assert pr_state == "MERGED"
    assert state.active_batch is None
    assert ["gh", "pr", "close", "42", "--comment", "Landed in batch PR #9."] in seen


def test_refresh_active_batch_leaves_superseded_member_open_and_refuses_unreviewed_pin(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    tip = "d8b9ef316acf485217e8da6c1f57b1046000f94e"
    closed: list[list[str]] = []
    detail: dict = {"headRefOid": tip, "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _review_rollup(), "comments": []}

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u"}), ""
        if cmd[:4] == ["gh", "pr", "view", "205"]:
            return 0, json.dumps(detail), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=pinned, review_head=pinned))]),
    )
    original = ub._pr_number_for_branch
    ub._pr_number_for_branch = lambda branch, repo_root, run: 205
    try:
        assert ub.refresh_active_batch(state, repo_root=tmp_path, run=fake_run) == "MERGED"
        assert closed == []
        assert state.active_batch is None
        assert [(e.branch, e.sha) for e in state.dock] == [("fix/104-queue-routing", pinned)]
        state.dock = []
        state.active_batch = ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=pinned, review_head=pinned))])
        detail["headRefOid"] = pinned
        detail["statusCheckRollup"] = []
        assert ub.refresh_active_batch(state, repo_root=tmp_path, run=fake_run) == "MERGED"
    finally:
        ub._pr_number_for_branch = original
    assert closed == []
    assert state.active_batch is None
    assert state.dock == []


def test_admit_eligible_prs_enqueues_only_green_reviewed_prs(tmp_path: Path) -> None:
    prs = [
        {
            "number": 101,
            "headRefName": "fix/green",
            "headRefOid": "a" * 40,
            "title": "fix: green",
            "isDraft": False, "baseRefName": "main",
            "labels": [],
            "body": "ok",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "OCR Code Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        },
        {
            "number": 102,
            "headRefName": "fix/solo",
            "headRefOid": "b" * 40,
            "title": "fix: solo",
            "isDraft": False, "baseRefName": "main",
            "labels": [{"name": ub.LABEL_SOLO}],
            "body": "ok",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "OCR Code Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        },
        {
            "number": 103,
            "headRefName": "fix/unreviewed",
            "headRefOid": "c" * 40,
            "title": "fix: unreviewed",
            "isDraft": False, "baseRefName": "main",
            "labels": [],
            "body": "ok",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        },
    ]
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs), ""
        if "rev-parse" in cmd:
            return 0, "a" * 40 + "\n", ""
        if "log" in cmd:
            return 0, "fix: green\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver")
    res = ub.admit_eligible_prs(state, repo_root=tmp_path, run=fake_run)
    assert [item["pr"] for item in res["admitted"]] == [101]
    assert [e.branch for e in state.dock] == ["fix/green"]
    assert ["gh", "pr", "edit", "101", "--add-label", ub.LABEL_QUEUED] in seen


def test_admission_refuses_to_pin_branch_head_that_differs_from_reviewed_pr_head(tmp_path: Path) -> None:
    pr = _green_pr(205, "fix/104-queue-routing", "main")
    pr["headRefOid"] = "d8b9ef316acf485217e8da6c1f57b1046000f94e"

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([pr]), ""
        if "rev-parse" in cmd and "--verify" in cmd:
            return 0, "ec0368afa98a4062a04a64b36ff6b6f39c120565\n", ""
        if "log" in cmd:
            return 0, "fix: lane routing\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver")
    res = ub.admit_eligible_prs(state, repo_root=tmp_path, run=fake_run)
    assert res["admitted"] == []
    assert res["skipped"] == [{"pr": 205, "branch": "fix/104-queue-routing", "reason": "branch head changed before admission"}]
    assert state.dock == []


def test_pr_admission_blockers_rejects_ocr_only_and_held_or_unrepaired_ocr() -> None:
    head = "a" * 40
    base_pr = {
        "number": 157,
        "headRefName": "fix/sample",
        "headRefOid": head,
        "title": "fix: sample",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
    }

    ocr_only = {
        **base_pr,
        "statusCheckRollup": [
            {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ],
    }
    assert ub._pr_admission_blockers(ocr_only, tracked_branches=set()) == "review-loop not passed"

    held_repair = {
        **base_pr,
        "statusCheckRollup": [
            {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
        "comments": [
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": head, "components": {"repair": {"state": "held:tier0"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            }
        ],
    }
    assert ub._pr_admission_blockers(held_repair, tracked_branches=set()) == "repair not settled (held:tier0)"

    unrepaired_ocr = {
        **base_pr,
        "statusCheckRollup": [
            {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
        "comments": [
            {
                "author": {"login": "jaxver"},
                "body": "<!-- ocr-summary -->\n🔍 **OpenCodeReview** found **3** issue(s) in this PR.",
            },
            {
                "author": {"login": "jaxver"},
                "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{head}"}} ocr-review-state -->',
            },
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": head, "components": {"repair": {"state": "success"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            },
        ],
    }
    assert ub._pr_admission_blockers(unrepaired_ocr, tracked_branches=set()) == "ocr findings awaiting repair (3)"

    low_only_ocr = {
        **base_pr,
        "statusCheckRollup": unrepaired_ocr["statusCheckRollup"],
        "comments": [
            {
                "author": {"login": "github-actions[bot]"},
                "body": "<!-- ocr-summary -->\n🔍 **OpenCodeReview** found **2** issue(s) in this PR.\n\n![bug · low](https://img.shields.io/badge/bug-low-green)\n\n![test · low](https://img.shields.io/badge/test-low-green)",
            },
            {
                "author": {"login": "github-actions[bot]"},
                "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{head}"}} ocr-review-state -->',
            },
            unrepaired_ocr["comments"][2],
        ],
    }
    assert ub._pr_admission_blockers(low_only_ocr, tracked_branches=set()) is None
    high_ocr = {
        **low_only_ocr,
        "comments": [
            {**low_only_ocr["comments"][0], "body": low_only_ocr["comments"][0]["body"] + "\n\n![bug · high](https://img.shields.io/badge/bug-high-red)"},
            *low_only_ocr["comments"][1:],
        ],
    }
    assert ub._pr_admission_blockers(high_ocr, tracked_branches=set()) == "ocr findings awaiting repair (2)"

    repaired_ocr = {
        **unrepaired_ocr,
        "comments": [
            *unrepaired_ocr["comments"],
            {
                "author": {"login": "github-actions"},
                "body": f"# [agent-pr-repair] Automated repair summary (head {head})\n\n## Safe fixes applied or declined\n- applied",
            },
        ],
    }
    assert ub._pr_admission_blockers(repaired_ocr, tracked_branches=set()) is None


def test_pr_admission_blockers_accepts_workflow_dispatch_review_loop_state_comment() -> None:
    head = "e" * 40
    base_pr = {
        "number": 158,
        "headRefName": "factory/issue-2279",
        "headRefOid": head,
        "title": "fix: sample",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"workflowName": "Lint", "name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    loop_state_ok = {
        "author": {"login": "github-actions"},
        "body": (
            f"Reviewed head SHA: {head}\n"
            "<!-- agent-pr-review-loop-state\n"
            + json.dumps({"head_sha": head, "components": {"repair": {"state": "success"}}})
            + "\nagent-pr-review-loop-state -->"
        ),
    }

    clean_dispatched = {**base_pr, "comments": [loop_state_ok]}
    assert ub._pr_admission_blockers(clean_dispatched, tracked_branches=set()) is None

    repaired_dispatched = {
        **base_pr,
        "comments": [
            {"author": {"login": "github-actions[bot]"}, "body": "<!-- ocr-summary -->\n🔍 **OpenCodeReview** found **2** issue(s) in this PR."},
            {"author": {"login": "github-actions[bot]"}, "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{head}"}} ocr-review-state -->'},
            {"author": {"login": "github-actions"}, "body": f"# [agent-pr-repair] Automated repair summary (head {head})\n\n- applied"},
            loop_state_ok,
        ],
    }
    assert ub._pr_admission_blockers(repaired_dispatched, tracked_branches=set()) is None

    refused_dispatched = {
        **base_pr,
        "comments": [
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": head, "components": {"repair": {"state": "refused:push"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            }
        ],
    }
    assert ub._pr_admission_blockers(refused_dispatched, tracked_branches=set()) == "repair not settled (refused:push)"

    stale_head_state = {
        **base_pr,
        "comments": [
            {
                "author": {"login": "github-actions"},
                "body": (
                    "Reviewed head SHA: " + "0" * 40 + "\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": "0" * 40, "components": {"repair": {"state": "success"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            }
        ],
    }
    assert ub._pr_admission_blockers(stale_head_state, tracked_branches=set()) is None

    untrusted_state = {
        **base_pr,
        "comments": [{**loop_state_ok, "author": {"login": "someone-else"}}],
    }
    assert ub._pr_admission_blockers(untrusted_state, tracked_branches=set()) == "review-loop not passed"


def test_admit_eligible_prs_fetches_rollup_and_comments_only_for_unfiltered_candidates(tmp_path: Path) -> None:
    head = "b" * 40
    prs = [
        {
            "number": 301,
            "headRefName": "fix/already-queued",
            "headRefOid": "c" * 40,
            "title": "fix: already queued",
            "isDraft": False, "baseRefName": "main",
            "labels": [{"name": ub.LABEL_QUEUED}],
            "body": "ok",
            "mergeable": "MERGEABLE",
        },
        {
            "number": 302,
            "headRefName": "fix/candidate",
            "headRefOid": head,
            "title": "fix: candidate",
            "isDraft": False, "baseRefName": "main",
            "labels": [],
            "body": "ok",
            "mergeable": "MERGEABLE",
        },
    ]
    viewed: list[str] = []
    list_fields: list[str] = []

    def fake_run(cmd: list[str], cwd: Path | None) -> tuple[int, str, str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            list_fields.append(cmd[-1])
            return 0, json.dumps(prs), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            viewed.append(cmd[3])
            return (
                0,
                json.dumps(
                    {
                        "statusCheckRollup": [
                            {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
                            {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        ],
                        "comments": [],
                    }
                ),
                "",
            )
        return 0, "", ""

    state = ub.BatchState(user="jaxver")
    res = ub.admit_eligible_prs(state, repo_root=tmp_path, dry_run=True, run=fake_run)
    assert len(list_fields) == 1
    assert "statusCheckRollup" not in list_fields[0]
    assert viewed == ["302"]
    assert [item["pr"] for item in res["admitted"]] == [302]


def test_reconcile_labels_uses_single_snapshot_query(tmp_path: Path) -> None:
    seen: list[list[str]] = []
    snapshot = [
        {"number": 9, "headRefName": "batch/jaxver-x", "labels": []},
        {"number": 160, "headRefName": "feat/item-140", "headRefOid": "a" * 40, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": _review_rollup(), "comments": []},
        {"number": 174, "headRefName": "feat/item-107", "labels": []},
        {"number": 146, "headRefName": "perf/old", "labels": [{"name": ub.LABEL_QUEUED}]},
    ]

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(snapshot), ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="feat/item-140", sha="a" * 40, title="feat: feat/item-140", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=160, base="main", sha="a" * 40, review_head="a" * 40))]),
        dock=[_entry("feat/item-107")],
    )
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    read_calls = [c for c in seen if c[:3] in (["gh", "pr", "list"], ["gh", "pr", "view"])]
    assert len(read_calls) == 1
    assert "added batch to #9" in fixes
    assert "added batch-sailed to #160" in fixes
    assert "removed batch-queued from #160" in fixes
    assert "added batch-queued to #174" in fixes
    assert "removed batch-queued from #146" in fixes


def test_reconcile_labels_dry_run_reports_without_editing(tmp_path: Path) -> None:
    seen: list[list[str]] = []
    snapshot = [
        {"number": 9, "headRefName": "batch/jaxver-x", "labels": []},
        {"number": 160, "headRefName": "feat/item-140", "headRefOid": "a" * 40, "baseRefName": "main", "labels": [{"name": ub.LABEL_QUEUED}], "statusCheckRollup": _review_rollup(), "comments": []},
        {"number": 174, "headRefName": "feat/item-107", "labels": []},
        {"number": 146, "headRefName": "perf/old", "labels": [{"name": ub.LABEL_QUEUED}]},
    ]

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(snapshot), ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[ub.DockEntry(branch="feat/item-140", sha="a" * 40, title="feat: feat/item-140", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=160, base="main", sha="a" * 40, review_head="a" * 40))]),
        dock=[_entry("feat/item-107")],
    )
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run, dry_run=True)
    assert fixes == [
        "would add batch to #9",
        "would add batch-sailed to #160",
        "would remove batch-queued from #160",
        "would add batch-queued to #174",
        "would remove batch-queued from #146",
    ]
    assert len(seen) == 1
    assert [c for c in seen if c[:3] == ["gh", "pr", "edit"]] == []


def test_reconcile_labels_dry_run_fallback_path_makes_no_edit(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            return 0, json.dumps([{"number": 160}]), ""
        if cmd[:4] == ["gh", "pr", "view", "160"]:
            return 0, json.dumps({"labels": [{"name": ub.LABEL_SAILED}]}), ""
        if cmd[:3] == ["gh", "pr", "list"] and "--label" in cmd:
            if cmd[cmd.index("--label") + 1] == ub.LABEL_QUEUED:
                return 0, json.dumps([{"number": 146}]), ""
            return 0, "[]", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 1, "", "snapshot unavailable"
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/item-140")])
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run, dry_run=True)
    assert fixes == [
        "would add batch-queued to #160",
        "would remove batch-sailed from #160",
        "would remove batch-queued from #146",
    ]
    assert [c for c in seen if c[:3] == ["gh", "pr", "edit"]] == []


def test_batch_status_never_edits_labels_from_an_empty_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[list[str]] = []
    snapshot = [
        {"number": 160, "headRefName": "feat/item-140", "labels": [{"name": ub.LABEL_QUEUED}]},
        {"number": 161, "headRefName": "feat/item-141", "labels": [{"name": ub.LABEL_SAILED}]},
    ]

    def recorder(cmd, cwd=None):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        seen.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(snapshot), ""
        return 0, "", ""

    monkeypatch.setattr(ub, "_default_run", recorder)
    rc = ub.main(["--state-file", str(tmp_path / "missing.json"), "--user", "jaxver", "--json", "status"])
    assert rc == 0
    assert len(seen) == 1
    assert [c for c in seen if c[:3] == ["gh", "pr", "edit"]] == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["label_drift"] == ["would remove batch-queued from #160", "would remove batch-sailed from #161"]
    assert "label_fixes" not in payload


def test_batch_status_persists_adoption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    branch = "batch/jaxver-20261205-130000"
    pr_url = "https://github.com/o/r/pull/9"
    member = _entry("feat/a")
    state_file = tmp_path / "batch.json"
    ub.save_state(state_file, ub.BatchState(user="jaxver", dock=[member]))
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=REPO + "\n", stderr="")
        calls.append(cmd)
        stdout = ""
        if "--format=%ct" in cmd:
            stdout = str(int(datetime.now(timezone.utc).timestamp()))
        elif "ls-remote" in cmd:
            stdout = f"abc123\trefs/heads/{branch}\n"
        elif "rev-parse" in cmd and any("feat/a" in str(part) for part in cmd):
            stdout = "a" * 40
        elif "log" in cmd:
            stdout = "chore(batch): merge feat/a (aaaaaaaaa)\n"
        elif cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1] if "--head" in cmd else ""
            if head == "feat/a":
                stdout = json.dumps([{"number": 31, "state": "OPEN", "isDraft": False, "baseRefName": "main", "reviewDecision": "", "headRefOid": "a" * 40, "labels": [], "statusCheckRollup": _review_rollup(), "comments": []}])
            else:
                stdout = json.dumps({"number": 9, "url": pr_url, "state": "OPEN"}) if "--head" in cmd else "[]"
        elif cmd[:4] == ["gh", "pr", "view", "9"]:
            stdout = json.dumps({"state": "OPEN", "url": pr_url})
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(ub.subprocess, "run", fake_run)
    rc = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "--json", "status"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["adopted"]["pr_number"] == 9
    persisted = ub.load_state(state_file, user="jaxver")
    assert persisted.dock == []
    assert persisted.active_batch is not None
    assert persisted.active_batch.branch == branch
    assert persisted.active_batch.pr_number == 9
    assert [(m.branch, m.sha) for m in persisted.active_batch.members] == [(member.branch, member.sha)]
    assert persisted.active_batch.members[0].reviewed == ub.ReviewedRevision(number=31, base="main", sha="a" * 40, repo=REPO, review_head="a" * 40)
    assert [cmd for cmd in calls if cmd[:3] == ["gh", "pr", "create"]] == []


def test_reconcile_labels_leaves_correct_labels_alone(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"labels": [{"name": ub.LABEL_BATCH}]}), ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, "[]", ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        active_batch=ub.ActiveBatch(branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t", members=[]),
    )
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    assert fixes == []


def test_sail_records_stdout_when_merge_conflict_has_empty_stderr(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "merge" in cmd and "--abort" not in cmd:
            return 1, "CONFLICT (content): Merge conflict in src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        dock=[ub.DockEntry(branch="feat/conflict", sha="abc1234", title="feat: x", enqueued_at="2026-12-03T00:00:00Z")],
    )
    with pytest.raises(RuntimeError, match="Merge conflict in src/pkg/batch.py"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, run=fake_run)


def test_reconcile_labels_leaves_labels_alone_when_a_docked_branch_lookup_fails(tmp_path: Path) -> None:
    edits: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            return 1, "", "HTTP 403: API rate limit exceeded"
        if cmd[:3] == ["gh", "pr", "list"] and "--limit" in cmd:
            return 1, "", "HTTP 403: API rate limit exceeded"
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 160}]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            edits.append(cmd)
        return 0, "", ""

    state = ub.BatchState(user="jaxver")
    state.dock.append(ub.DockEntry(branch="feat/item-140", sha="d45d374826", title="t", enqueued_at="2026-12-02T11:30:10+00:00"))
    fixes = ub.reconcile_labels(state, repo_root=tmp_path, run=fake_run)
    assert edits == []
    assert fixes == ["label reconcile skipped: gh could not look up the PR for feat/item-140; labels left unchanged"]


def test_sail_refuses_partial_batch_when_one_member_conflicts(tmp_path: Path) -> None:
    created = False

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        nonlocal created
        if "merge" in cmd and "--abort" not in cmd:
            if cmd[-1] == "conflictsha":
                return 1, "CONFLICT (content): Merge conflict in src/pkg/batch.py\n", ""
            return 0, "", ""
        if "gh" in cmd and "pr" in cmd and "create" in cmd:
            created = True
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[
        ub.DockEntry(branch="feat/clean", sha="cleansha", title="feat: clean", enqueued_at="2026-12-03T00:00:00Z"),
        ub.DockEntry(branch="feat/conflict", sha="conflictsha", title="feat: conflict", enqueued_at="2026-12-03T00:00:00Z"),
    ])
    with pytest.raises(RuntimeError, match="refusing partial sail.*feat/conflict.*Merge conflict in src/pkg/batch.py"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, run=fake_run)
    assert created is False


def test_sail_aborts_before_push_when_merge_integrity_fails(tmp_path: Path) -> None:
    pushed = False

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        nonlocal pushed
        if len(cmd) >= 2 and "merge_integrity.py" in str(cmd[1]):
            return 1, "", "merge_integrity: lost content"
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if "push" in cmd:
            pushed = True
        return 0, "", ""

    state = ub.BatchState(
        user="jaxver",
        dock=[ub.DockEntry(branch="feat/loss", sha="abc1234", title="feat: x", enqueued_at="2026-12-03T00:00:00Z")],
    )
    with pytest.raises(RuntimeError, match="merge_integrity failed"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, run=fake_run)
    assert not pushed


def test_sail_refuses_member_moved_after_review_without_review_evidence(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    tip = "d8b9ef316acf485217e8da6c1f57b1046000f94e"
    merged: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "merge-base" in cmd:
            return 1, "", ""
        if "rev-parse" in cmd and "origin/fix/104-queue-routing^{commit}" in cmd:
            return 0, tip + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            return 0, json.dumps([{
                "number": 205,
                "baseRefName": "main",
                "state": "OPEN",
                "headRefOid": tip,
                "labels": [],
                "comments": [
                    {"author": {"login": "jaxver"}, "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{pinned}"}} ocr-review-state -->'},
                    {"author": {"login": "github-actions"}, "body": f"# [agent-pr-repair]\n(head {pinned})"},
                ],
                "statusCheckRollup": [{"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }]), ""
        if "merge" in cmd and "--abort" not in cmd:
            merged.append(cmd[-1])
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat())])
    with pytest.raises(RuntimeError, match="refusing sail: member fix/104-queue-routing moved from reviewed ec0368afa9 to d8b9ef316a without review evidence: review-loop not passed"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert merged == []
    assert state.active_batch is None


def test_sail_repins_a_reviewed_member_and_keeps_immutable_members(tmp_path: Path) -> None:
    tip = "b" * 40
    merged: list[str] = []
    looked_up: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "rev-parse" in cmd and "origin/feat/moved^{commit}" in cmd:
            return 0, tip + "\n", ""
        if "rev-parse" in cmd and "origin/feat/same^{commit}" in cmd:
            return 0, "a" * 40 + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            if "statusCheckRollup" in " ".join(cmd):
                looked_up.append(cmd[cmd.index("--head") + 1])
            head = {"feat/moved": tip, "feat/same": "a" * 40}[cmd[cmd.index("--head") + 1]]
            return 0, json.dumps([{"number": 3201, "baseRefName": "main", "state": "OPEN", "headRefOid": head, "labels": [], "comments": [], "statusCheckRollup": _review_rollup()}]), ""
        if "merge" in cmd and "--abort" not in cmd:
            merged.append(cmd[-1])
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/moved"), _entry("feat/same")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert merged == [tip, "a" * 40]
    assert set(looked_up) == {"feat/moved", "feat/same"}
    assert [m["branch"] for m in result["included"]] == ["feat/moved", "feat/same"]
    assert [m.sha for m in state.active_batch.members] == [tip, "a" * 40]


DRIFT_OUTPUT = (
    "  formal-outbox-handoff: src/app/sync.py"
    "::SyncWorker.flush changed since 844b302.\n"
    "  FAILED: formal-drift\n"
)


def test_sail_self_heals_formal_drift_and_repushes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ub, "FORMAL_ACCEPT_COMMAND", (sys.executable, "scripts/check.py", "--accept", "{skill}"))
    pushes: list[list[str]] = []
    accepts: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd and "origin" in cmd:
            pushes.append(cmd)
            if len(pushes) == 1:
                return 1, DRIFT_OUTPUT, ""
            return 0, "", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if "check.py" in [str(part) for part in cmd] or any("check.py" in str(part) for part in cmd):
            if "--accept" in cmd:
                accepts.append(cmd)
                return 0, "", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/a")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    assert len(pushes) == 2
    assert len(accepts) == 1
    assert "formal-outbox-handoff" in [str(x) for x in accepts[0]]
    assert "--accept" in accepts[0]


def test_sail_raises_hook_detail_when_drift_accept_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ub, "FORMAL_ACCEPT_COMMAND", (sys.executable, "scripts/check.py", "--accept", "{skill}"))
    pushes: list[list[str]] = []
    accepts: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd and "origin" in cmd:
            pushes.append(cmd)
            return 1, DRIFT_OUTPUT, ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if any("check.py" in str(part) for part in cmd) and "--accept" in cmd:
            accepts.append(cmd)
            return 1, "", "Traceback: scenario failed"
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/a")])
    with pytest.raises(RuntimeError) as exc:
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    message = str(exc.value)
    assert "changed since 844b302" in message
    assert "git push origin batch/" in message
    assert len(pushes) == 1
    assert len(accepts) == 1


def test_sail_raises_stdout_detail_when_push_fails_without_drift(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd and "origin" in cmd:
            return 1, "remote: permission denied to branch\n", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/a")])
    with pytest.raises(RuntimeError, match="permission denied to branch"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
def test_pr_admission_blockers_evaluates_conclusion_when_status_stuck_in_progress() -> None:
    base_pr = {
        "number": 145,
        "headRefName": "fix/ghost-check",
        "headRefOid": "a" * 40,
        "title": "fix: ghost check",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
    }
    passing_reviews = [
        {"workflowName": "OCR Code Review", "name": "review", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ]

    ghost_success = {
        **base_pr,
        "statusCheckRollup": [
            *passing_reviews,
            {
                "name": "Ruff correctness",
                "status": "IN_PROGRESS",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-04T15:01:07Z",
            },
        ],
    }
    assert ub._pr_admission_blockers(ghost_success, tracked_branches=set()) is None

    ghost_failure = {
        **base_pr,
        "statusCheckRollup": [
            *passing_reviews,
            {
                "name": "Ruff correctness",
                "status": "IN_PROGRESS",
                "conclusion": "FAILURE",
                "completedAt": "2026-12-04T15:01:07Z",
            },
        ],
    }
    assert ub._pr_admission_blockers(ghost_failure, tracked_branches=set()) == "check failed: Ruff correctness (FAILURE)"

    genuinely_pending = {
        **base_pr,
        "statusCheckRollup": [
            *passing_reviews,
            {
                "name": "Ruff correctness",
                "status": "IN_PROGRESS",
                "conclusion": "",
            },
        ],
    }
    assert ub._pr_admission_blockers(genuinely_pending, tracked_branches=set()) == "check pending: Ruff correctness"


def test_pr_admission_requires_exact_ocr_and_review_receipt_heads() -> None:
    earlier_head = "a" * 40
    new_head = "b" * 40
    base_pr = {
        "number": 146,
        "headRefName": "fix/ocr-once",
        "headRefOid": new_head,
        "title": "fix: ocr once per PR",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"workflowName": "PR Review Loop", "name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }

    after_repair_commit = {
        **base_pr,
        "comments": [
            {
                "author": {"login": "jaxver"},
                "body": "<!-- ocr-summary -->\n🔍 **OpenCodeReview** found **2** issue(s) in this PR.",
            },
            {
                "author": {"login": "jaxver"},
                "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{earlier_head}"}} ocr-review-state -->',
            },
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {new_head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": new_head, "components": {"repair": {"state": "success"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            },
        ],
    }
    assert ub._pr_admission_blockers(after_repair_commit, tracked_branches=set()) == "ocr findings awaiting repair (2)"
    repaired_on_ocr_head = {
        **after_repair_commit,
        "comments": [
            *after_repair_commit["comments"],
            {
                "author": {"login": "github-actions"},
                "body": f"# [agent-pr-repair] Automated repair summary (head {earlier_head})\n\n- applied",
            },
        ],
    }
    assert ub._pr_admission_blockers(repaired_on_ocr_head, tracked_branches=set()) is None
    exact_marker = {
        **after_repair_commit,
        "comments": [
            {
                "author": {"login": "jaxver"},
                "body": f'<!-- ocr-review-state {{"last_reviewed_head":"{new_head}"}} ocr-review-state -->',
            },
            after_repair_commit["comments"][2],
        ],
    }
    assert ub._pr_admission_blockers(exact_marker, tracked_branches=set()) is None
    missing_ocr_head = {
        **exact_marker,
        "comments": [
            {"author": {"login": "jaxver"}, "body": '<!-- ocr-review-state {"last_reviewed_head":""} ocr-review-state -->'},
            exact_marker["comments"][1],
        ],
    }
    assert ub._pr_admission_blockers(missing_ocr_head, tracked_branches=set()) == "ocr review head unknown"
    missing_loop_receipt = {
        **exact_marker,
        "comments": [
            exact_marker["comments"][0],
            {
                "author": {"login": "github-actions"},
                "body": "<!-- agent-pr-review-loop-state\n"
                + json.dumps({"head_sha": new_head, "components": {"repair": {"state": "success"}}})
                + "\nagent-pr-review-loop-state -->",
            },
        ],
    }
    assert ub._pr_admission_blockers(missing_loop_receipt, tracked_branches=set()) == "review loop reviewed head unknown"
    mismatched_loop_receipt = {
        **exact_marker,
        "comments": [
            exact_marker["comments"][0],
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {earlier_head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": new_head, "components": {"repair": {"state": "success"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            },
        ],
    }
    assert ub._pr_admission_blockers(mismatched_loop_receipt, tracked_branches=set()) is None
    waived_stale_marker = {**after_repair_commit, "labels": [{"name": "ocr-waived"}]}
    assert ub._pr_admission_blockers(waived_stale_marker, tracked_branches=set()) is None

    still_held_on_new_head = {
        **exact_marker,
        "comments": [
            *exact_marker["comments"],
            {
                "author": {"login": "github-actions"},
                "body": (
                    f"Reviewed head SHA: {new_head}\n"
                    "<!-- agent-pr-review-loop-state\n"
                    + json.dumps({"head_sha": new_head, "components": {"repair": {"state": "held:tier0"}}})
                    + "\nagent-pr-review-loop-state -->"
                ),
            },
        ],
    }
    assert ub._pr_admission_blockers(still_held_on_new_head, tracked_branches=set()) == "repair not settled (held:tier0)"


def test_sail_prepares_the_worktree_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", (sys.executable, "-m", "example_setup"))
    setups: list[Path] = []
    pushes: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[1:3] == ["-m", "example_setup"]:
            setups.append(Path(cwd))
            return 0, "ready", ""
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        if "push" in cmd:
            pushes.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/a")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    assert len(setups) == 1 and setups[0] != tmp_path
    assert setups[0].name.startswith("user-batch-wt-")
    assert pushes

def test_batch_worktree_bypasses_a_git_shim_that_overlays_worktrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = "/usr/bin/git" if Path("/usr/bin/git").is_file() else "git"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([git, "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run([git, "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "file.txt").write_text("x", encoding="utf-8")
    subprocess.run([git, "-C", str(repo), "add", "file.txt"], check=True)
    subprocess.run([git, "-C", str(repo), "commit", "-qm", "init"], check=True)
    origin = tmp_path / "origin.git"
    subprocess.run([git, "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run([git, "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run([git, "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run([git, "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    marker = tmp_path / "shim-called"
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    shim = fakebin / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *" worktree "*) printf "%s\\n" "$*" >> "$SHIM_MARKER"; exit 1 ;;\n'
        "esac\n"
        f'exec {git} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("SHIM_MARKER", str(marker))
    monkeypatch.setattr(ub, "_prepare_worktree_runtime", lambda worktree_dir, run: None)
    with ub._batch_worktree(repo, "main", "user-batch-wt-", ub._default_run) as worktree_dir:
        assert (worktree_dir / "file.txt").read_text(encoding="utf-8") == "x"
    assert not marker.exists()
    assert not worktree_dir.exists()


def test_sail_aborts_when_worktree_setup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", (sys.executable, "-m", "example_setup"))
    pushes: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[1:3] == ["-m", "example_setup"]:
            return 1, "", "no cargo on PATH"
        if "push" in cmd:
            pushes.append(list(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/a")])
    with pytest.raises(RuntimeError, match="worktree setup failed"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert pushes == []


def test_sail_handles_worktree_setup_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ub, "WORKTREE_SETUP_COMMAND", (sys.executable, "-m", "example_setup"))
    setup_timeouts: list[int] = []
    pushes: list[list[str]] = []

    def fake_run(cmd: list[str], *, timeout: int, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=REPO + "\n", stderr="")
        if cmd[1:3] == ["-m", "example_setup"]:
            setup_timeouts.append(timeout)
            raise subprocess.TimeoutExpired(cmd, timeout)
        if "push" in cmd:
            pushes.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ub.subprocess, "run", fake_run)
    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/a")])
    with pytest.raises(RuntimeError, match="worktree setup timed out"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0))
    assert setup_timeouts == [4800]
    assert pushes == []


def test_batch_push_guard_rejects_a_manual_batch_branch_push(monkeypatch: pytest.MonkeyPatch) -> None:
    from gh_batch_merge import batch_push_guard as guard

    monkeypatch.setattr("sys.stdin", io.StringIO("refs/heads/batch/jaxver-1 abc refs/heads/batch/jaxver-1 def\n"))
    monkeypatch.delenv(guard.BATCH_PUSH_MARKER, raising=False)
    assert guard.main([]) == 1

    monkeypatch.setenv(guard.BATCH_PUSH_MARKER, "1")
    monkeypatch.setattr("sys.stdin", io.StringIO("refs/heads/batch/jaxver-1 abc refs/heads/batch/jaxver-1 def\n"))
    assert guard.main([]) == 0

    monkeypatch.delenv(guard.BATCH_PUSH_MARKER, raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("refs/heads/feat/x abc refs/heads/feat/x def\n"))
    assert guard.main([]) == 0


def test_sail_pushes_carry_the_batch_marker_and_clear_it(tmp_path: Path) -> None:
    markers_at_push: list[str | None] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "push" in cmd:
            markers_at_push.append(os.environ.get(ub.BATCH_PUSH_MARKER))
        if "diff" in cmd:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/a")])
    result = ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert result["sailed"] is True
    assert markers_at_push and set(markers_at_push) == {"1"}
    assert os.environ.get(ub.BATCH_PUSH_MARKER) is None


@pytest.mark.parametrize("pr_list_output", ["", "null\n"])
def test_tick_adopts_an_orphaned_batch_branch(tmp_path: Path, pr_list_output: str) -> None:
    member = "101d7b5bff" + "0" * 30

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "abc123\trefs/heads/batch/jaxver-20261205-130000\n", ""
        if "--format=%ct" in cmd:
            return 0, str(int(_ts(0).timestamp())) + "\n", ""
        if "fetch" in joined:
            return 0, "", ""
        if "rev-parse" in cmd and cmd[-1].endswith("^{commit}"):
            return 0, member + "\n", ""
        if "log" in joined and "--format=%s" in cmd:
            return 0, f"chore(batch): merge feat/item-107 ({member})\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            if head == "feat/item-107":
                return 0, json.dumps([{"number": 31, "state": "OPEN", "isDraft": False, "baseRefName": "main", "reviewDecision": "", "headRefOid": member, "labels": [], "statusCheckRollup": _review_rollup(), "comments": []}]), ""
            return 0, pr_list_output, ""
        if joined.startswith("gh pr create"):
            return 0, "https://github.com/o/r/pull/9\n", ""
        if "diff" in joined and "--name-only" in joined:
            return 0, "src/pkg/batch.py\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[_entry("feat/item-107")])
    state.dock[0].sha = member
    adopted = ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(0), run=fake_run)
    assert adopted is not None
    assert adopted["pr_number"] == 9
    assert state.active_batch is not None and state.active_batch.pr_number == 9
    assert [m.branch for m in state.active_batch.members] == ["feat/item-107"]
    assert state.dock == []


@pytest.mark.parametrize("state_name", ["MERGED", "CLOSED"])
def test_adoption_skips_a_branch_whose_batch_pr_already_merged_or_closed(tmp_path: Path, state_name: str) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "abc123\trefs/heads/batch/jaxver-20261205-130000\n", ""
        if "--format=%ct" in cmd:
            return 0, str(int(_ts(0).timestamp())) + "\n", ""
        if "log" in joined and "--format=%s" in cmd:
            return 0, "chore(batch): merge feat/item-107 (101d7b5bf)\n", ""
        if joined.startswith("gh pr list"):
            return 0, json.dumps({"number": 155, "url": "https://github.com/o/r/pull/155", "state": state_name}) + "\n", ""
        if joined.startswith("gh pr create"):
            raise AssertionError("must not open a batch PR for a landed or closed batch branch")
        return 0, "", ""

    member = _entry("feat/item-107")
    member.sha = "101d7b5bff"
    state = ub.BatchState(user="jaxver", max_branches=1, dock=[member])
    adopted = ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(0), run=fake_run)
    assert adopted is None
    assert state.active_batch is None
    assert state.dock == [member]


def test_adoption_skips_a_stale_orphan_batch_branch(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if "ls-remote" in cmd:
            return 0, "abc123\trefs/heads/batch/jaxver-20261204-084725\n", ""
        if "--format=%ct" in cmd:
            return 0, str(int(_ts(-12 * 60).timestamp())) + "\n", ""
        return 0, "", ""

    member = _entry("feat/item-107")
    state = ub.BatchState(user="jaxver", dock=[member])
    adopted = ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(0), run=fake_run)
    assert adopted is None
    assert state.active_batch is None
    assert state.dock == [member]


def test_adoption_skips_an_orphan_branch_whose_members_are_all_merged(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if "ls-remote" in joined:
            return 0, "abc123 refs/heads/batch/jaxver-20261208-122433", ""
        if "--format=%ct" in cmd:
            return 0, str(int(_ts(0).timestamp())), ""
        if "fetch" in joined:
            return 0, "", ""
        if "log" in joined and "--format=%s" in cmd:
            return 0, "chore(batch): merge test/batch-case (a2477b08b4)", ""
        if "merge-base" in joined and "--is-ancestor" in joined:
            return 0, "", ""
        if joined.startswith("gh pr list"):
            return 0, "", ""
        if joined.startswith("gh pr create"):
            return 0, "https://github.com/o/r/pull/9", ""
        if "diff" in joined and "--name-only" in joined:
            return 0, "src/pkg/batch.py", ""
        return 0, "", ""

    member = _entry("other/branch")
    state = ub.BatchState(user="jaxver", dock=[member])
    adopted = ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(0), run=fake_run)
    assert adopted is None
    assert state.active_batch is None
    assert state.dock == [member]


def test_adoption_does_not_create_a_pr_or_delete_the_branch_when_listing_fails(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        calls.append(list(cmd))
        if "--format=%ct" in cmd:
            return 0, str(int(_ts(0).timestamp())) + "\n", ""
        if "ls-remote" in cmd:
            return 0, "abc123\trefs/heads/batch/jaxver-20261205-130000\n", ""
        if "log" in cmd:
            return 0, "chore(batch): merge feat/a (aaaaaaaaa)\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 1, "", "network unavailable"
        if cmd[:3] == ["gh", "pr", "create"]:
            return 1, "", "PR already exists"
        return 0, "", ""

    member = _entry("feat/a")
    state = ub.BatchState(user="jaxver", dock=[member])
    with pytest.raises(RuntimeError, match="gh pr list --head batch/jaxver-20261205-130000 failed: network unavailable"):
        ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, now=_ts(30), run=fake_run)
    assert [cmd for cmd in calls if cmd[:3] == ["gh", "pr", "create"] or "--delete" in cmd] == []
    assert state.active_batch is None
    assert state.dock == [member]


def test_adoption_skipped_while_an_active_batch_is_recorded(tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        calls.append(" ".join(cmd))
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1, dock=[])
    state.active_batch = ub.ActiveBatch(branch="batch/jaxver-1", pr_number=5, pr_url="u", opened_at=_ts(0), members=[])
    assert ub.adopt_orphaned_batch_branch(state, repo_root=tmp_path, run=fake_run) is None
    assert calls == []


def test_push_failure_detail_surfaces_the_failing_section_not_the_tail() -> None:
    failing_line = "  FAILED tests/test_scheduler.py::test_empty_queue_returns_idle"
    output = (
        "cumulative branch validation (scope-selected)" + chr(10)
        + "  FAILED: formal-drift" + chr(10)
        + "  formal-update-install: UpdateStateMachine changed since a8253a4" + chr(10)
        + failing_line + chr(10)
        + "  touched-tests: FAIL - blocked from pushing" + chr(10)
        + "error: failed to push some refs"
    )

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        return 1, output, ""

    with pytest.raises(RuntimeError, match="test_empty_queue_returns_idle"):
        ub._push_candidate(Path("/tmp/nonexistent-wt"), "batch/jaxver-x", fake_run)


def test_push_failure_detail_falls_back_to_the_tail_without_failure_markers() -> None:
    detail = ub._push_failure_detail(chr(10).join("ok line %d" % i for i in range(60)), "")
    assert detail.startswith("ok line")
    assert "ok line 59" in detail


def test_enqueue_resolves_the_remote_tip_when_a_stale_local_branch_shadows_it(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if joined.startswith("git -C") and "rev-parse" in joined and "origin/feat/a^" in joined:
            return 0, "9d28e7242f996f8dfeba3f861dacfe6a11513f45\n", ""
        if joined.startswith("git -C") and "rev-parse" in joined and "feat/a^" in joined:
            return 0, "101d7b5bff500a6b5e8fbebb7a82c5f37bf1465f\n", ""
        if "log" in joined:
            return 0, "test(frontend): stale branch shadow\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1)
    entry = ub.enqueue_branch(state, repo_root=tmp_path, branch="feat/a", now=_ts(0), run=fake_run)
    assert entry.sha == "9d28e7242f996f8dfeba3f861dacfe6a11513f45"


def test_enqueue_falls_back_to_the_local_branch_without_a_remote_ref(tmp_path: Path) -> None:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        joined = " ".join(cmd)
        if "rev-parse" in joined and "origin/" in joined:
            return 1, "", "unknown ref"
        if "rev-parse" in joined and "feat/a^" in joined:
            return 0, "101d7b5bff500a6b5e8fbebb7a82c5f37bf1465f\n", ""
        if "log" in joined:
            return 0, "local only\n", ""
        return 0, "", ""

    state = ub.BatchState(user="jaxver", max_branches=1)
    entry = ub.enqueue_branch(state, repo_root=tmp_path, branch="feat/a", now=_ts(0), run=fake_run)
    assert entry.sha == "101d7b5bff500a6b5e8fbebb7a82c5f37bf1465f"


def _green_pr(number: int, branch: str, base: str) -> dict:
    return {
        "number": number,
        "headRefName": branch,
        "baseRefName": base,
        "headRefOid": str(number)[-1] * 40,
        "title": f"feat: {branch}",
        "isDraft": False,
        "labels": [],
        "body": "ok",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"name": "OCR Code Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Grumpy Review", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Ruff correctness", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }


def _admit(prs: list[dict], tmp_path: Path, state: "ub.BatchState") -> dict:
    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(prs), ""
        if "rev-parse" in cmd and "--verify" in cmd:
            branch = str(cmd[-1]).removeprefix("origin/").removesuffix("^{commit}")
            for pr in prs:
                if pr.get("headRefName") == branch:
                    return 0, str(pr.get("headRefOid") or "") + "\n", ""
        if "rev-parse" in cmd:
            return 0, "a" * 40 + "\n", ""
        if "log" in cmd:
            return 0, "feat\n", ""
        return 0, "", ""

    return ub.admit_eligible_prs(state, repo_root=tmp_path, run=fake_run)


def test_a_pr_stacked_on_a_docked_branch_joins_the_dock_after_its_base(tmp_path: Path) -> None:
    prs = [
        _green_pr(121, "feat/child", "feat/parent"),
        _green_pr(120, "feat/parent", "main"),
    ]
    state = ub.BatchState(user="jaxver")
    res = _admit(prs, tmp_path, state)
    assert [item["pr"] for item in res["admitted"]] == [120, 121]
    assert [e.branch for e in state.dock] == ["feat/parent", "feat/child"]


def test_a_pr_stacked_on_a_branch_outside_the_batch_is_skipped(tmp_path: Path) -> None:
    prs = [_green_pr(121, "feat/child", "feat/parent")]
    state = ub.BatchState(user="jaxver")
    res = _admit(prs, tmp_path, state)
    assert res["admitted"] == []
    assert res["skipped"] == [
        {"pr": 121, "branch": "feat/child", "reason": "base feat/parent is not docked or sailed in this batch"}
    ]


def test_ocr_waived_label_satisfies_user_batch_readiness() -> None:
    pr = _green_pr(122, "refactor/halve-1", "main")
    pr["labels"] = [{"name": "ocr-waived"}]
    pr["comments"] = []
    assert ub._pr_admission_blockers(pr, tracked_branches=set()) is None


def test_ocr_waived_label_ignores_failed_or_cancelled_ocr_checks() -> None:
    pr = _green_pr(123, "fix/ocr-waived-failed", "main")
    pr["labels"] = [{"name": "ocr-waived"}]
    pr["statusCheckRollup"] = [
        {"name": "tier0", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "Lint"},
        {"name": "review", "status": "COMPLETED", "conclusion": "FAILURE", "workflowName": "OCR Code Review"},
        {"name": "OCR review", "status": "COMPLETED", "conclusion": "CANCELLED", "workflowName": ""},
        {"name": "repair", "status": "COMPLETED", "conclusion": "SUCCESS", "workflowName": "PR Review Loop"},
    ]
    assert ub._pr_admission_blockers(pr, tracked_branches=set()) is None


def test_prune_closed_dock_branches_drops_merged_and_closed_prs(tmp_path: Path) -> None:
    states = {
        "feat/merged": [{"number": 1, "state": "MERGED"}],
        "feat/closed": [{"number": 2, "state": "CLOSED"}],
        "feat/open": [{"number": 3, "state": "OPEN"}],
    }

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        branch = cmd[cmd.index("--head") + 1]
        return 0, json.dumps(states.get(branch, [])), ""

    state = ub.BatchState(user="jaxver", dock=[_entry(name) for name in states])
    removed = ub.prune_closed_dock_branches(state, repo_root=tmp_path, run=run)
    assert removed == ["feat/merged", "feat/closed"]
    assert [entry.branch for entry in state.dock] == ["feat/open"]


def test_batch_status_drops_a_docked_branch_whose_pr_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "batch.json"
    ub.save_state(state_file, ub.BatchState(user="jaxver", dock=[_entry("feat/merged"), _entry("feat/open")]))

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=REPO + "\n", stderr="")
        stdout = ""
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            head = cmd[cmd.index("--head") + 1]
            stdout = json.dumps([{"number": 7, "state": "MERGED" if head == "feat/merged" else "OPEN"}])
        elif cmd[:3] == ["gh", "pr", "list"]:
            stdout = "[]"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(ub.subprocess, "run", fake_run)
    rc = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "--json", "status"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [entry["branch"] for entry in payload["dock"]] == ["feat/open"]
    assert [entry.branch for entry in ub.load_state(state_file, user="jaxver").dock] == ["feat/open"]


def test_refresh_closes_only_the_landed_member_after_fix_forward_replay_of_208(tmp_path: Path) -> None:
    pinned = "ec0368afa98a4062a04a64b36ff6b6f39c120565"
    fix_sha = "d8b9ef316acf485217e8da6c1f57b1046000f94e"
    later_tip = "c1e528a4" + "0" * 32
    numbers = {"fix/104-queue-routing": 205, "fix/unrelated-later": 206}
    heads = {205: fix_sha, 206: later_tip}
    closed: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:4] == ["gh", "pr", "view", "9"]:
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-02T15:00:00Z", "url": "u"}), ""
        if cmd[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps({"headRefOid": heads[int(cmd[3])], "baseRefName": "main", "labels": [{"name": ub.LABEL_SAILED}], "statusCheckRollup": _review_rollup(), "comments": []}), ""
        if cmd[:3] == ["gh", "pr", "close"]:
            closed.append(cmd[3])
        if cmd[:2] == ["git", "-C"] and "merge-base" in cmd:
            return (0 if cmd[-2] == fix_sha else 1), "", ""
        return 0, "", ""

    active = ub.ActiveBatch(
        branch="batch/jaxver-x", pr_number=9, pr_url="u", opened_at="t",
        members=[
            ub.DockEntry(branch="fix/104-queue-routing", sha=pinned, title="fix: lane routing", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=pinned, review_head=pinned)),
            ub.DockEntry(branch="fix/unrelated-later", sha="e" * 40, title="fix: later", enqueued_at=_ts(0).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=206, base="main", sha="e" * 40, review_head="e" * 40)),
        ],
        fix_forwards=[ub.DockEntry(branch="fix/104-queue-routing", sha=fix_sha, title="fix: forward", enqueued_at=_ts(1).isoformat(), reviewed=ub.ReviewedRevision(repo=REPO, number=205, base="main", sha=fix_sha, review_head=fix_sha))],
    )
    state = ub.BatchState(user="jaxver", active_batch=active)
    original = ub._pr_number_for_branch
    ub._pr_number_for_branch = lambda branch, repo_root, run: numbers[branch]
    try:
        assert ub.refresh_active_batch(state, repo_root=tmp_path, run=fake_run) == "MERGED"
    finally:
        ub._pr_number_for_branch = original
    assert closed == ["205"]
    assert state.active_batch is None


def test_sail_fails_closed_when_a_docked_member_cannot_be_fetched(tmp_path: Path) -> None:
    merged: list[str] = []

    def fake_run(cmd, cwd):
        if cmd[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        if cmd[:2] == ["git", "-C"] and "fetch" in cmd and "feat/x" in cmd:
            return 1, "", "network unreachable\n"
        if "merge-base" in cmd:
            return 1, "", ""
        if "merge" in cmd and "--abort" not in cmd and "merge-base" not in cmd:
            merged.append(cmd[-1])
        return 0, "", ""

    state = ub.BatchState(user="jaxver", dock=[_entry("feat/x")])
    with pytest.raises(RuntimeError, match="refusing sail: member feat/x git fetch origin feat/x failed: network unreachable"):
        ub.sail_batch(state, repo_root=tmp_path, force=True, now=_ts(0), run=fake_run)
    assert merged == []
    assert state.active_batch is None
