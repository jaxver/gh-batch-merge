from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

import pytest

from gh_batch_merge import batch_bisect
from gh_batch_merge import user_batch as ub


def _ts(offset_minutes: int = 0) -> datetime:
    return datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=offset_minutes)


def _entry(branch: str, idx: int = 0) -> ub.DockEntry:
    return ub.DockEntry(
        branch=branch,
        sha=f"{idx:x}" * 40,
        title=f"feat: {branch}",
        enqueued_at=_ts(idx).isoformat(),
    )


def _active_state(branches: Sequence[str], *, pr_number: int | None = 4200) -> ub.BatchState:
    return ub.BatchState(
        user="jaxver",
        base="main",
        active_batch=ub.ActiveBatch(
            branch="batch/jaxver-20261225-120000",
            pr_number=pr_number,
            pr_url=f"https://github.com/owner/repo/pull/{pr_number}" if pr_number else "",
            opened_at=_ts(0).isoformat(),
            members=[_entry(branch, idx + 1) for idx, branch in enumerate(branches)],
        ),
    )


def test_select_bisect_subsets_even_split() -> None:
    members = [_entry("feat/a", 1), _entry("feat/b", 2), _entry("feat/c", 3), _entry("feat/d", 4)]
    left, right = batch_bisect.select_bisect_subsets(members)
    assert [m.branch for m in left] == ["feat/a", "feat/b"]
    assert [m.branch for m in right] == ["feat/c", "feat/d"]

    left2, right2 = batch_bisect.select_bisect_subsets(members[:2])
    assert [m.branch for m in left2] == ["feat/a"]
    assert [m.branch for m in right2] == ["feat/b"]


def test_select_bisect_subsets_odd_split() -> None:
    members = [_entry(f"feat/{i}", i + 1) for i in range(5)]
    left, right = batch_bisect.select_bisect_subsets(members)
    assert [m.branch for m in left] == ["feat/0", "feat/1"]
    assert [m.branch for m in right] == ["feat/2", "feat/3", "feat/4"]

    left3, right3 = batch_bisect.select_bisect_subsets(members[:3])
    assert [m.branch for m in left3] == ["feat/0"]
    assert [m.branch for m in right3] == ["feat/1", "feat/2"]


@pytest.mark.parametrize("count", [0, 1])
def test_select_bisect_subsets_rejects_fewer_than_two(count: int) -> None:
    members = [_entry(f"feat/{i}", i + 1) for i in range(count)]
    with pytest.raises(ValueError, match="at least 2"):
        batch_bisect.select_bisect_subsets(members)


def test_identify_culprit_by_paths_matches_and_normalises() -> None:
    members = [_entry("feat/a", 1), _entry("origin/feat/b", 2), _entry("feat/c", 3)]
    changed = {
        "feat/a": ["./src/pkg/alpha.py", "docs/readme.md"],
        "feat/b": ["src\\pkg\\beta.py"],
        "origin/feat/c": ["src\\\\pkg\\\\gamma.py"],
    }
    assert [
        m.branch
        for m in batch_bisect.identify_culprit_by_paths(members, ["./src\\pkg\\beta.py"], changed)
    ] == ["origin/feat/b"]
    assert [
        m.branch
        for m in batch_bisect.identify_culprit_by_paths(members, ["src/pkg/alpha.py", "./src/pkg/gamma.py"], changed)
    ] == ["feat/a", "feat/c"]
    assert [
        m.branch
        for m in batch_bisect.identify_culprit_by_paths(members, ["././src/pkg/alpha.py"], changed)
    ] == ["feat/a"]
    assert batch_bisect.identify_culprit_by_paths(members, ["other/file.py"], changed) == []
    assert batch_bisect.identify_culprit_by_paths(members, [], changed) == []


def test_evict_member_requires_active_batch_and_present_culprit(tmp_path: Path) -> None:
    empty_state = ub.BatchState(user="jaxver", base="main")
    with pytest.raises(ValueError, match="no active batch"):
        batch_bisect.evict_member(empty_state, "feat/a", repo_root=tmp_path)

    state = _active_state(["feat/a", "feat/b"])
    with pytest.raises(ValueError, match="not a member"):
        batch_bisect.evict_member(state, "feat/missing", repo_root=tmp_path)
    with pytest.raises(ValueError, match="must not be empty"):
        batch_bisect.evict_member(state, "   ", repo_root=tmp_path)


def test_evict_member_dry_run_does_not_mutate_or_run_commands(tmp_path: Path) -> None:
    state = _active_state(["feat/a", "feat/b", "feat/c"])
    calls: list[list[str]] = []

    def fail_if_called(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        calls.append(list(cmd))
        raise AssertionError(f"unexpected command during dry-run: {cmd}")

    result = batch_bisect.evict_member(
        state,
        "origin/feat/b",
        repo_root=tmp_path,
        dry_run=True,
        now=_ts(10),
        run=fail_if_called,
    )
    assert calls == []
    assert result["dry_run"] is True
    assert result["evicted"]["branch"] == "feat/b"
    assert [m["branch"] for m in result["remaining_members"]] == ["feat/a", "feat/c"]
    assert result["needs_resail"] is True
    assert result["label_error"] == ""
    assert state.active_batch is not None
    assert [m.branch for m in state.active_batch.members] == ["feat/a", "feat/b", "feat/c"]


def test_evict_member_partial_updates_state_removes_label_and_comments(tmp_path: Path) -> None:
    state = _active_state(["feat/a", "feat/bad", "feat/c"], pr_number=4200)
    calls: list[list[str]] = []

    def fake_run(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([
                {"number": 101, "state": "CLOSED"},
                {"number": 105, "state": "OPEN"},
                {"number": 102, "state": "OPEN"},
            ]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 0, "", ""
        if cmd[:3] == ["gh", "pr", "comment"]:
            return 0, "", ""
        raise AssertionError(f"unexpected command: {cmd}")

    evict_time = _ts(15)
    result = batch_bisect.evict_member(
        state,
        "origin/feat/bad",
        repo_root=tmp_path,
        dry_run=False,
        now=evict_time,
        run=fake_run,
    )
    assert result["dry_run"] is False
    assert result["evicted"]["branch"] == "feat/bad"
    assert [m["branch"] for m in result["remaining_members"]] == ["feat/a", "feat/c"]
    assert result["needs_resail"] is True
    assert result["label_error"] == ""
    assert result["comment_error"] == ""
    assert state.active_batch is not None
    assert [m.branch for m in state.active_batch.members] == ["feat/a", "feat/c"]

    assert calls[0] == ["gh", "pr", "list", "--state", "all", "--head", "feat/bad", "--json", "number,state"]
    assert calls[1] == ["gh", "pr", "edit", "105", "--remove-label", "batch-sailed"]
    assert calls[2][:4] == ["gh", "pr", "comment", "105"]
    comment_body = calls[2][calls[2].index("--body") + 1]
    assert "feat/bad" in comment_body
    assert "PR #4200" in comment_body
    assert evict_time.isoformat() in comment_body
    assert "batch-sailed" in comment_body


def test_evict_last_member_clears_active_batch(tmp_path: Path) -> None:
    state = _active_state(["feat/only"], pr_number=4300)
    calls: list[list[str]] = []

    def fake_run(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 200, "state": "CLOSED"}]), ""
        return 0, "", ""

    result = batch_bisect.evict_member(
        state,
        "feat/only",
        repo_root=tmp_path,
        now=_ts(20),
        run=fake_run,
    )
    assert state.active_batch is None
    assert result["evicted"]["branch"] == "feat/only"
    assert result["remaining_members"] == []
    assert result["needs_resail"] is False
    assert result["label_error"] == ""
    assert calls[1] == ["gh", "pr", "edit", "200", "--remove-label", "batch-sailed"]
    assert calls[2][:4] == ["gh", "pr", "comment", "200"]


def test_evict_member_handles_no_pr_and_gh_failures(tmp_path: Path) -> None:
    state = _active_state(["feat/a", "feat/b"])

    def no_pr_run(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        return 0, "[]", ""

    result = batch_bisect.evict_member(state, "feat/a", repo_root=tmp_path, run=no_pr_run)
    assert result["label_error"] == ""
    assert result["comment_error"] == ""
    assert state.active_batch is not None
    assert [m.branch for m in state.active_batch.members] == ["feat/b"]

    state_list_fail = _active_state(["feat/a", "feat/b"])

    def list_fail(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        return 1, "", "auth expired"

    res_list_fail = batch_bisect.evict_member(state_list_fail, "feat/a", repo_root=tmp_path, run=list_fail)
    assert "gh pr list" in res_list_fail["label_error"]
    assert "auth expired" in res_list_fail["label_error"]
    assert state_list_fail.active_batch is not None
    assert [m.branch for m in state_list_fail.active_batch.members] == ["feat/a", "feat/b"]

    state_edit_fail = _active_state(["feat/a", "feat/b"])
    comment_bodies: list[str] = []

    def edit_and_comment_fail(cmd: Sequence[str], cwd: Path | None) -> tuple[int, str, str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 77, "state": "OPEN"}]), ""
        if cmd[:3] == ["gh", "pr", "edit"]:
            return 1, "", "label missing"
        if cmd[:3] == ["gh", "pr", "comment"]:
            comment_bodies.append(cmd[cmd.index("--body") + 1])
            return 1, "", "rate limited"
        raise AssertionError(cmd)

    res_fail = batch_bisect.evict_member(state_edit_fail, "feat/a", repo_root=tmp_path, run=edit_and_comment_fail)
    assert "gh pr edit 77" in res_fail["label_error"]
    assert "label missing" in res_fail["label_error"]
    assert "gh pr comment 77" in res_fail["comment_error"]
    assert "rate limited" in res_fail["comment_error"]
    assert comment_bodies
    assert "could not be removed" in comment_bodies[0]
    assert "has been removed" not in comment_bodies[0]


def test_cli_parser_accepts_evict_subcommand() -> None:
    args = ub.build_parser().parse_args(["evict", "feat/bad"])
    assert args.action == "evict"
    assert args.branch == "feat/bad"
    assert args.dry_run is False

    dry_args = ub.build_parser().parse_args(["evict", "origin/feat/bad", "--dry-run"])
    assert dry_args.action == "evict"
    assert dry_args.branch == "origin/feat/bad"
    assert dry_args.dry_run is True


def test_cli_evict_dry_run_and_execute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    state_file = tmp_path / "batch.json"
    state = _active_state(["feat/a", "feat/b"], pr_number=4400)
    ub.save_state(state_file, state)

    calls: list[list[str]] = []

    def fake_default_run(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([{"number": 300, "state": "OPEN"}]), ""
        return 0, "", ""

    monkeypatch.setattr(ub, "_default_run", fake_default_run)

    rc_dry = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "--json", "evict", "feat/b", "--dry-run"])
    assert rc_dry == 0
    payload_dry = json.loads(capsys.readouterr().out)
    assert payload_dry["dry_run"] is True
    assert payload_dry["evicted"]["branch"] == "feat/b"
    assert payload_dry["needs_resail"] is True
    assert calls == []
    reloaded_after_dry = ub.load_state(state_file, user="jaxver")
    assert reloaded_after_dry.active_batch is not None
    assert [m.branch for m in reloaded_after_dry.active_batch.members] == ["feat/a", "feat/b"]

    rc_exec = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "--json", "evict", "feat/b"])
    assert rc_exec == 0
    payload_exec = json.loads(capsys.readouterr().out)
    assert payload_exec["dry_run"] is False
    assert payload_exec["evicted"]["branch"] == "feat/b"
    assert [m["branch"] for m in payload_exec["remaining_members"]] == ["feat/a"]
    assert payload_exec["needs_resail"] is True
    reloaded = ub.load_state(state_file, user="jaxver")
    assert reloaded.active_batch is not None
    assert [m.branch for m in reloaded.active_batch.members] == ["feat/a"]

    rc_last = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "evict", "feat/a"])
    assert rc_last == 0
    text_out = capsys.readouterr().out
    assert "Evicted feat/a" in text_out
    assert "needs_resail=False" in text_out
    assert ub.load_state(state_file, user="jaxver").active_batch is None

    rc_missing = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "--json", "evict", "feat/a"])
    assert rc_missing == 1
    assert "error" in json.loads(capsys.readouterr().out)


def test_cli_evict_reports_github_failure_and_keeps_state_on_lookup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    state_file = tmp_path / "batch.json"
    ub.save_state(state_file, _active_state(["feat/a", "feat/b"], pr_number=4500))

    def failing_run(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str, str]:
        return 1, "", "auth expired"

    monkeypatch.setattr(ub, "_default_run", failing_run)
    monkeypatch.setattr(batch_bisect, "_default_run", failing_run)

    rc = ub.main(["--repo-root", str(tmp_path), "--state-file", str(state_file), "--user", "jaxver", "evict", "feat/b"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "auth expired" in captured.err
    reloaded = ub.load_state(state_file, user="jaxver")
    assert reloaded.active_batch is not None
    assert [m.branch for m in reloaded.active_batch.members] == ["feat/a", "feat/b"]


def test_unified_cli_help_for_bisect_and_push_guard(capsys: pytest.CaptureFixture[str]) -> None:
    from gh_batch_merge import cli

    assert cli.main(["--help"]) == 0
    assert "gh-batch-merge" in capsys.readouterr().out

    with pytest.raises(SystemExit) as bisect_exc:
        cli.main(["bisect", "--help"])
    assert bisect_exc.value.code == 0
    assert "gh-batch-merge bisect" in capsys.readouterr().out

    with pytest.raises(SystemExit) as guard_exc:
        cli.main(["push-guard", "--help"])
    assert guard_exc.value.code == 0
    assert "gh-batch-merge push-guard" in capsys.readouterr().out


def test_bisect_cli_split(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "batch.json"
    ub.save_state(state_file, _active_state(["feat/a", "feat/b", "feat/c", "feat/d"], pr_number=120))
    assert batch_bisect.main(["split", "--state-file", str(state_file)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [m["branch"] for m in payload["left"]] == ["feat/a", "feat/b"]
    assert [m["branch"] for m in payload["right"]] == ["feat/c", "feat/d"]
