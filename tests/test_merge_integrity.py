from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "gh_batch_merge" / "merge_integrity.py"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}

PY_BASE = "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n"
CS_BASE = (
    "public class Svc\n{\n"
    "    public int Alpha()\n    {\n        return 1;\n    }\n\n"
    "    public int Beta()\n    {\n        return 2;\n    }\n}\n"
)


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, env=GIT_ENV, text=True, capture_output=True, check=check)


def write(repo: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")


def commit(repo: Path, files: dict[str, str | None], message: str) -> None:
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)


def build_merge(tmp_path: Path, base, main, feat, merged) -> tuple[Path, str]:
    """Build base -> (main, feat) -> merge commit whose tree is auto-merge plus the `merged` overlay."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, base, "base")
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, feat, "feat")
    git(repo, "checkout", "-q", "main")
    commit(repo, main, "main")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "feat", check=False)
    write(repo, merged)
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-edit")
    return repo, git(repo, "rev-parse", "HEAD").stdout.strip()


def run_cli(repo: Path, merge: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--merge", merge],
        text=True, capture_output=True, check=False,
    )
    if proc.returncode == 2:
        raise AssertionError(f"merge_integrity errored: {proc.stderr.strip()}")
    return proc.returncode, json.loads(proc.stdout)


def run_cli_range(repo: Path, before: str) -> tuple[int, list[dict]]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--before", before],
        text=True, capture_output=True, check=False,
    )
    if proc.returncode == 2:
        raise AssertionError(f"merge_integrity errored: {proc.stderr.strip()}")
    return proc.returncode, json.loads(proc.stdout)


def test_clean_merge_passes(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"m.py": "def m():\n    return 0\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        merged={},
    )
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []


def test_dropped_python_function_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": "def bar():\n    return 2\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "def foo():" in f["sample"] for f in report["findings"])


def test_dropped_csharp_method_flagged(tmp_path: Path) -> None:
    merged_cs = CS_BASE.replace("    public int Beta()\n    {\n        return 2;\n    }\n", "")
    repo, merge = build_merge(
        tmp_path,
        base={"Svc.cs": CS_BASE},
        main={"notes.txt": "x\n"},
        feat={"Svc.cs": "// feat\n" + CS_BASE},
        merged={"Svc.cs": merged_cs},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "public int Beta()" in f["sample"] for f in report["findings"])


def test_renamed_symbol_in_resolution_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": PY_BASE.replace("def foo", "def qux")},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any("def foo():" in f.get("sample", []) for f in report["findings"])


def test_moved_symbol_in_resolution_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": "def bar():\n    return 2\n", "b.py": "def foo():\n    return 1\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any("def foo():" in f.get("sample", []) for f in report["findings"])


def test_intentional_file_deletion_not_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": None},
    )
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []


def test_body_hunk_drop_from_both_parents_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": PY_BASE + "# main note\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": PY_BASE.replace("    return 2\n", "")},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "return 2" in " ".join(f["sample"]) for f in report["findings"])


def test_dropped_duplicate_line_flagged(tmp_path: Path) -> None:
    duplicate_guard = "def f():\n    return 1\n    return 1\n"
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": duplicate_guard},
        main={"notes.txt": "x\n"},
        feat={"a.py": duplicate_guard + "# feat note\n"},
        merged={"a.py": "def f():\n    return 1\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any(
        f["reason"] == "dropped_lines" and f["missing_count"] == 1 and "return 1" in f["sample"]
        for f in report["findings"]
    )


def test_yaml_inline_comment_edit_not_flagged(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    repo, merge = build_merge(
        tmp_path,
        base={"a.yaml": "description: Select the run\n"},
        main={"m.py": "def m():\n    return 0\n"},
        feat={"a.yaml": "description: Select the run #33 and verify\n"},
        merged={"a.yaml": "description: Select the run\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []


def test_yaml_value_change_still_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.yaml": "description: Select the run and verify after reopening\n"},
        main={"m.py": "def m():\n    return 0\n"},
        feat={"a.yaml": "description: Select the run and verify after reopening\n"},
        merged={"a.yaml": "description: Select the run\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "verify after reopening" in f["sample"][0] for f in report["findings"])


def test_side_taking_resolution_not_flagged(tmp_path: Path) -> None:
    main_version = PY_BASE + "# main only\n"
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": main_version},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": main_version},
    )
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []


def test_range_mode_flags_mid_range_merge_with_non_merge_tip(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "# feat note\n"},
        merged={"a.py": "def bar():\n    return 2\n"},
    )
    git(repo, "commit", "-q", "--allow-empty", "-m", "post-merge fix commit")
    before = git(repo, "rev-parse", "HEAD~2").stdout.strip()
    code, reports = run_cli_range(repo, before)
    assert code == 1
    assert [report["merge"] for report in reports] == [merge]
    assert any(f["reason"] == "dropped_lines" for f in reports[0]["findings"])


def test_range_mode_clean_merge_with_non_merge_tip_passes(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"m.py": "def m():\n    return 0\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        merged={},
    )
    git(repo, "commit", "-q", "--allow-empty", "-m", "post-merge fix commit")
    before = git(repo, "rev-parse", "HEAD~2").stdout.strip()
    code, reports = run_cli_range(repo, before)
    assert code == 0
    assert [report["merge"] for report in reports] == [merge]
    assert reports[0]["findings"] == []


def test_range_mode_without_merges_is_clean(tmp_path: Path) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"a.py": PY_BASE}, "base")
    first = git(repo, "rev-parse", "HEAD").stdout.strip()
    commit(repo, {"a.py": PY_BASE + "# later\n"}, "second")
    code, reports = run_cli_range(repo, first)
    assert code == 0
    assert reports == []


def _conflicting_edit(tmp_path: Path, merged: str | None):
    return build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": PY_BASE.replace("return 1", "return 10")},
        feat={"a.py": PY_BASE.replace("return 1", "return 11")},
        merged={"a.py": merged},
    )


def test_conflict_hunk_resolved_by_taking_one_code_side_not_flagged(tmp_path: Path) -> None:
    repo, merge = _conflicting_edit(tmp_path, PY_BASE.replace("return 1", "return 10"))
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []
    [warning] = report["warnings"]
    assert warning["reason"] == "conflict_side_dropped"
    assert "return 11" in warning["sample"]


def test_conflict_hunk_hand_merge_losing_both_sides_flagged(tmp_path: Path) -> None:
    repo, merge = _conflicting_edit(tmp_path, PY_BASE.replace("return 1", "return 12"))
    code, report = run_cli(repo, merge)
    assert code == 1
    assert report["findings"][0]["sample"] == ["return 10", "return 11"]


def test_modify_delete_conflict_resolved_as_delete_flagged(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": PY_BASE.replace("return 2", "return 20")},
        feat={"a.py": PY_BASE.replace("    return 2\n", "")},
        merged={"a.py": PY_BASE.replace("    return 2\n", "")},
    )
    code, report = run_cli(repo, merge)
    assert code == 1
    assert report["findings"][0]["sample"] == ["return 20"]


def test_acknowledged_hand_merge_is_reported_not_failed(tmp_path: Path) -> None:
    repo, merge = _conflicting_edit(tmp_path, PY_BASE.replace("return 1", "return 12"))
    acks = repo / ".gh-batch-merge" / "integrity-acks.json"
    acks.parent.mkdir(parents=True)
    acks.write_text(json.dumps([{"merge": merge[:12], "file": "a.py", "reason": "both sides superseded"}]), encoding="utf-8")
    code, report = run_cli(repo, merge)
    assert code == 0
    assert report["findings"] == []
    assert report["acknowledged"][0]["reason"] == "both sides superseded"


def test_ack_without_reason_or_short_sha_is_ignored(tmp_path: Path) -> None:
    repo, merge = _conflicting_edit(tmp_path, PY_BASE.replace("return 1", "return 12"))
    acks = repo / ".gh-batch-merge" / "integrity-acks.json"
    acks.parent.mkdir(parents=True)
    acks.write_text(json.dumps([
        {"merge": merge[:12], "file": "a.py", "reason": "  "},
        {"merge": merge[:7], "file": "a.py", "reason": "too short"},
    ]), encoding="utf-8")
    code, _ = run_cli(repo, merge)
    assert code == 1


def test_line_shared_by_both_conflict_sides_needs_only_one_copy() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("merge_integrity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    auto = "<<<<<<< a\nimport os\nx = 1\n=======\nimport os\ny = 2\n>>>>>>> b\n"
    resolved = module.significant_lines("import os\nx = 1\ny = 2\n")
    assert not (module.expected_lines(auto, resolved) - resolved)



def build_squash(tmp_path: Path, base, main, feat, squashed_tree, pr_number=901):
    """Build base -> (main, feat) -> squash commit whose tree is `squashed_tree`.

    Returns (repo, squash_sha, feature_sha). The squash commit mimics GitHub's:
    single parent on main, subject 'Title (#N)', committer noreply@github.com.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, base, "base")
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, feat, "feat: feature")
    feature_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    commit(repo, main, "main move")
    write(repo, squashed_tree)
    git(repo, "add", "-A")
    env = {
        **GIT_ENV,
        "GIT_COMMITTER_NAME": "GitHub",
        "GIT_COMMITTER_EMAIL": "noreply@github.com",
    }
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", f"Do the thing (#{pr_number})"],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )
    return repo, git(repo, "rev-parse", "HEAD").stdout.strip(), feature_sha


def fake_gh_bin(tmp_path: Path, payload: dict[str, str]) -> Path:
    """A gh stand-in that emulates `gh pr view N --json headRefOid,state`."""
    body = json.dumps({"headRefOid": payload.get("headRefOid", ""), "state": payload.get("state", "MERGED")})
    script = tmp_path / "fake-gh.sh"
    script.write_text("#!/bin/sh\nprintf '%s\\n' '" + body + "'\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def failing_gh_bin(tmp_path: Path) -> Path:
    """A gh stand-in that exits 1 (no token, rate limit, outage)."""
    script = tmp_path / "failing-gh.sh"
    script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_clean_squash_passes(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"m.py": "def m():\n    return 0\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []
    assert report["kind"] == "squash"


def test_squash_that_dropped_feature_content_flagged(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "def baz():\n    return 3\n"},
        squashed_tree={"a.py": PY_BASE},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "def baz():" in f["sample"] for f in report["findings"])




def test_stale_branch_squash_overwriting_main_change_flagged(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": PY_BASE + "def main_only():\n    return 9\n"},
        feat={"a.py": PY_BASE + "def baz():\n    return 3\n"},
        squashed_tree={"a.py": PY_BASE + "def baz():\n    return 3\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1, report
    assert any(
        f["reason"] == "stale_branch_overwrite" and f["missing_count"] == 2
        and "def main_only():" in "".join(f["sample"])
        for f in report["findings"]
    )
    assert not any(f["reason"] == "stale_branch_resurrection" for f in report["findings"])


def test_stale_branch_main_add_in_clean_region_flagged_as_dropped(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "alpha = 1\n"},
        main={"a.py": "alpha = 1\nbeta = 2\n"},
        feat={"a.py": "top = 0\nalpha = 1\n"},
        squashed_tree={"a.py": "top = 0\nalpha = 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1, report
    assert any(
        f["reason"] == "dropped_lines" and "beta = 2" in f["sample"]
        for f in report["findings"]
    )


def test_stale_branch_conflicting_edit_flagged_as_overwrite(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "value = 1\n"},
        main={"a.py": "value = 2\n"},
        feat={"a.py": "value = 3\n"},
        squashed_tree={"a.py": "value = 3\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1, report
    assert any(f["reason"] == "stale_branch_overwrite" and f["file"] == "a.py" for f in report["findings"])


def test_stale_branch_resurrection_of_main_deleted_lines_flagged(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "a\nb\n"},
        main={"a.py": "a\n"},
        feat={"a.py": "a\nb\n"},
        squashed_tree={"a.py": "a\nb\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1, report
    assert any(
        f["reason"] == "stale_branch_resurrection" and f["file"] == "a.py"
        and f["resurrected_count"] == 1 and "b" in f["sample"]
        for f in report["findings"]
    )


def test_stale_branch_head_resurrection_not_landed_passes(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "a\nb\n"},
        main={"a.py": "a\n"},
        feat={"a.py": "a\nb\n"},
        squashed_tree={"a.py": "a\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []


def test_stale_branch_duplicate_lines_landed_equals_main_passes(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.cs": "x();\nx();\nx();\nx();\n"},
        main={"a.cs": "x();\n"},
        feat={"a.cs": "x();\nx();\nx();\nx();\n"},
        squashed_tree={"a.cs": "x();\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []


def test_stale_branch_head_overwrite_not_landed_passes(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "value = 1\n"},
        main={"a.py": "value = 2\n"},
        feat={"a.py": "value = 3\n"},
        squashed_tree={"a.py": "value = 2\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []


def test_stale_branch_landed_finding_still_reported(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("merge_integrity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "a\nb\n"},
        main={"a.py": "a\n"},
        feat={"a.py": "a\nb\n"},
        squashed_tree={"a.py": "a\nb\n"},
    )
    main_parent = git(repo, "rev-parse", f"{squash}^").stdout.strip()
    findings = module.stale_branch_drops(repo, main_parent, feature, ["a.py"], landed_commit=squash)
    assert any(
        f["reason"] == "stale_branch_resurrection" and f["file"] == "a.py" for f in findings
    ), findings


def test_stale_branch_landed_read_failure_fails_closed(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("merge_integrity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "a\nb\n"},
        main={"a.py": "a\n"},
        feat={"a.py": "a\nb\n"},
        squashed_tree={"a.py": "a\nb\n"},
    )
    main_parent = git(repo, "rev-parse", f"{squash}^").stdout.strip()
    real_git = module.git

    def failing_git(repo_arg: Path, *args: str) -> str:
        if args[0] == "show" and args[1] == f"{squash}:a.py":
            raise subprocess.CalledProcessError(128, ["git", "show", args[1]])
        return real_git(repo_arg, *args)

    monkeypatch.setattr(module, "git", failing_git)
    with pytest.raises(subprocess.CalledProcessError, match="128"):
        module.stale_branch_drops(repo, main_parent, feature, ["a.py"], landed_commit=squash)


def test_stale_branch_absent_from_landed_tree_skipped(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("merge_integrity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    case = tmp_path / "absent"
    case.mkdir()
    repo, squash, feature = build_squash(
        case,
        base={"a.py": "a\nb\n"},
        main={"a.py": "a\n"},
        feat={"a.py": "a\nb\n"},
        squashed_tree={"a.py": None},
    )
    main_parent = git(repo, "rev-parse", f"{squash}^").stdout.strip()
    assert module.stale_branch_drops(repo, main_parent, feature, ["a.py"], landed_commit=squash) == []


def test_stale_branch_drops_early_returns(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("merge_integrity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp_path / "guards"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"a.py": PY_BASE}, "base")
    main_tip = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"a.py": PY_BASE + "def baz():\n    return 3\n"}, "feat")
    feat_tip = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert module.stale_branch_drops(repo, main_tip, feat_tip, ["a.py"]) == []
    git(repo, "checkout", "-q", "--orphan", "isolated")
    write(repo, {"a.py": None})
    commit(repo, {"z.py": "z\n"}, "isolated")
    isolated_tip = git(repo, "rev-parse", "HEAD").stdout.strip()
    assert module.merge_base(repo, main_tip, isolated_tip) is None
    assert module.stale_branch_drops(repo, main_tip, isolated_tip, ["z.py"]) == []


def test_two_parent_merge_with_pr_number_subject_not_stale_branch_checked(tmp_path: Path) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"a.py": PY_BASE.replace("return 1", "return 10")},
        feat={"a.py": PY_BASE.replace("return 1", "return 11")},
        merged={"a.py": PY_BASE.replace("return 1", "return 11")},
    )
    env = {**GIT_ENV, "GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--amend", "-m", "Merge the thing (#903)"],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )
    merge = git(repo, "rev-parse", "HEAD").stdout.strip()
    code, report = run_cli(repo, merge)
    assert code == 0, report
    assert report["findings"] == []
    assert "pr" not in report


def test_stale_branch_added_file_is_skipped(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"new.py": "def fresh():\n    return 1\n"},
        squashed_tree={"a.py": PY_BASE, "new.py": "def fresh():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []


def test_squash_that_merged_main_is_not_flagged(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "a\n"},
        main={"a.py": "a\nb\n"},
        feat={"a.py": "a\nb\nc\n"},
        squashed_tree={"a.py": "a\nb\nc\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []


def test_acknowledged_stale_branch_overwrite_is_reported_not_failed(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": "value = 1\n"},
        main={"a.py": "value = 2\n"},
        feat={"a.py": "value = 3\n"},
        squashed_tree={"a.py": "value = 3\n"},
    )
    acks = repo / ".gh-batch-merge" / "integrity-acks.json"
    acks.parent.mkdir(parents=True)
    acks.write_text(json.dumps([
        {"merge": squash[:12], "file": "a.py", "reason": "intentional revert of main's value change"},
    ]), encoding="utf-8")
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["acknowledged"][0]["reason"] == "intentional revert of main's value change"

def test_squash_range_scan_includes_squash_commits(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "def baz():\n    return 3\n"},
        squashed_tree={"a.py": PY_BASE},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    before = git(repo, "rev-parse", "HEAD~1").stdout.strip()
    code, reports = run_cli_range(repo, before)
    assert code == 1
    squashes = [r for r in reports if r.get("kind") == "squash"]
    assert len(squashes) == 1
    assert any(f["reason"] == "dropped_lines" for f in squashes[0]["findings"])


def test_ordinary_single_parent_commit_not_treated_as_squash(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    env = {**GIT_ENV, "GIT_COMMITTER_NAME": "Human", "GIT_COMMITTER_EMAIL": "h@example.com"}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "chore: sync (#901)"],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": "0" * 40})))
    before = git(repo, "rev-parse", "HEAD~1").stdout.strip()
    code, reports = run_cli_range(repo, before)
    assert code == 0, reports
    assert all(r.get("kind") != "squash" for r in reports)


def test_squash_with_unresolvable_head_reports_skip_and_fails(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(failing_gh_bin(tmp_path)))
    code, report = run_cli(repo, squash)
    assert code == 1
    assert report["findings"] == []
    assert "skipped" in report


def test_squash_looking_hand_edit_with_unmerged_pr_not_compared(tmp_path: Path, monkeypatch) -> None:
    repo, squash, feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"a.py": PY_BASE + "def baz():\n    return 3\n"},
        squashed_tree={"a.py": PY_BASE},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature, "state": "OPEN"})))
    code, report = run_cli(repo, squash)
    assert code == 0, report
    assert report["findings"] == []
    assert report["kind"] == "not-a-squash"


def test_squash_head_fetched_by_sha_from_origin_when_locally_absent(tmp_path: Path, monkeypatch) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    git(scratch, "init", "-q")
    git(scratch, "checkout", "-q", "-b", "main")
    commit(scratch, {"a.py": PY_BASE}, "base")
    git(scratch, "checkout", "-q", "-b", "feat")
    commit(scratch, {"a.py": PY_BASE + "def baz():\n    return 3\n"}, "feat: feature")
    feature_sha = git(scratch, "rev-parse", "HEAD").stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", str(scratch))
    git(repo, "fetch", "-q", "origin", "main")
    git(repo, "checkout", "-q", "-b", "main", "FETCH_HEAD")
    env = {**GIT_ENV, "GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "Do the thing (#902)"],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )
    squash = git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature_sha, "state": "MERGED"})))
    code, report = run_cli(repo, squash)
    assert code == 1
    assert any(f["reason"] == "dropped_lines" and "def baz():" in f["sample"] for f in report["findings"])
    assert report["parents"][1] == feature_sha


def test_squash_head_unfetchable_reports_skip(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": "f" * 40, "state": "MERGED"})))
    code, report = run_cli(repo, squash)
    assert code == 1
    assert report["findings"] == []
    assert "skipped" in report
    assert "not fetchable" in report["skipped"]


def test_squash_head_invalid_oid_reports_skip(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": "not-a-sha", "state": "MERGED"})))
    code, report = run_cli(repo, squash)
    assert code == 1
    assert "skipped" in report
    assert "headRefOid" in report["skipped"]


def test_range_mode_skipped_squash_is_loud_and_fails(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(failing_gh_bin(tmp_path)))
    before = git(repo, "rev-parse", "HEAD~1").stdout.strip()
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--before", before],
        text=True, capture_output=True, check=False,
    )
    assert proc.returncode == 1
    reports = json.loads(proc.stdout)
    skipped = [r for r in reports if r.get("skipped")]
    assert len(skipped) == 1
    assert skipped[0]["kind"] == "squash"
    assert "warning" in proc.stderr


def test_missing_gh_binary_reports_error_not_traceback(tmp_path: Path, monkeypatch) -> None:
    repo, squash, _feature = build_squash(
        tmp_path,
        base={"a.py": PY_BASE},
        main={"notes.txt": "x\n"},
        feat={"f.py": "def f():\n    return 1\n"},
        squashed_tree={"f.py": "def f():\n    return 1\n"},
    )
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(tmp_path / "no-such-gh"))
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--merge", squash],
        text=True, capture_output=True, check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert proc.stderr.startswith("merge_integrity:")


GUARDED = PY_BASE.replace("def bar():\n", "def bar():\n    if guard():\n        return 0\n")


def linear_repo(tmp_path: Path, versions: list[tuple[dict[str, str | None], str]]) -> tuple[Path, list[str]]:
    """Commit each (files, message) on main in order; returns the repo and the commit shas."""
    repo = tmp_path / "linear"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    shas = []
    for files, message in versions:
        commit(repo, files, message)
        shas.append(git(repo, "rev-parse", "HEAD").stdout.strip())
    return repo, shas


def test_commit_putting_file_back_to_older_version_flagged(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE, "notes.md": "docs\n"}, "docs: unrelated note"),
    ])
    code, report = run_cli(repo, shas[-1])
    assert code == 1, report
    [finding] = report["findings"]
    assert finding["reason"] == "reverted_to_older_version"
    assert finding["file"] == "a.py"
    assert "fix: add the guard" in finding["undoes"]
    assert "if guard():" in finding["sample"]


def test_restoring_content_a_previous_commit_dropped_passes(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE}, "docs: accidental revert"),
        ({"a.py": GUARDED}, "fix: restore the guard"),
    ])
    code, report = run_cli(repo, shas[-1])
    assert code == 0, report
    assert report["findings"] == []


def test_older_version_that_loses_no_lines_passes(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": GUARDED}, "base"),
        ({"a.py": PY_BASE}, "refactor: drop the guard"),
        ({"a.py": GUARDED}, "fix: the guard is needed after all"),
    ])
    code, report = run_cli(repo, shas[-1])
    assert code == 0, report


@pytest.mark.parametrize(
    "message",
    [
        "Revert \"fix: add the guard\"\n\nThis reverts commit 0123456789abcdef.",
        "Revert \"fix: add the guard\"",
        "ci: drop it\n\nContent-Revert: the guard broke the lane",
    ],
)
def test_deliberate_revert_is_acknowledged_not_failed(tmp_path: Path, message: str) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE}, message),
    ])
    code, report = run_cli(repo, shas[-1])
    assert code == 0, report
    assert report["findings"] == []
    [accepted] = report["acknowledged"]
    assert accepted["finding"] == "reverted_to_older_version"
    assert accepted["reason"].startswith("commit message: ")


def test_range_mode_flags_direct_push_revert_but_not_undo_of_unpushed_work(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE, "b.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"b.py": GUARDED}, "wip: try a guard in b"),
        ({"b.py": PY_BASE}, "wip: b does not need it"),
        ({"a.py": PY_BASE, "notes.md": "x\n"}, "docs: stale copy rides along"),
    ])
    code, reports = run_cli_range(repo, shas[1])
    assert code == 1, reports
    flagged = [(r["merge"], f["file"]) for r in reports for f in r["findings"]]
    assert flagged == [(shas[-1], "a.py")]


def test_squash_whose_head_put_main_file_back_flagged(tmp_path: Path, monkeypatch) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
    ])
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"a.py": PY_BASE, "f.py": "def f():\n    return 1\n"}, "ci: mechanical repair")
    feature = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    write(repo, {"a.py": PY_BASE, "f.py": "def f():\n    return 1\n"})
    git(repo, "add", "-A")
    env = {**GIT_ENV, "GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Propose mechanical CI repair (#142)"],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )
    squash = git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setenv("MERGE_INTEGRITY_GH", str(fake_gh_bin(tmp_path, {"headRefOid": feature})))
    code, report = run_cli(repo, squash)
    assert code == 1, report
    assert [(f["reason"], f["file"]) for f in report["findings"]] == [("reverted_to_older_version", "a.py")]


def _pr_merge_ref(tmp_path: Path, feat_message: str) -> tuple[Path, str]:
    """GitHub's refs/pull/N/merge shape: a merge commit of (main tip, PR head)."""
    repo, _ = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
    ])
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"a.py": PY_BASE, "f.py": "def f():\n    return 1\n"}, feat_message)
    git(repo, "checkout", "-q", "main")
    commit(repo, {"m.py": "def m():\n    return 0\n"}, "main moves on")
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "-m", "Merge feat into main", "feat")
    return repo, git(repo, "rev-parse", "HEAD").stdout.strip()


def run_cli_pr(repo: Path, merge_ref: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--pr-merge", merge_ref],
        text=True, capture_output=True, check=False,
    )
    if proc.returncode == 2:
        raise AssertionError(f"merge_integrity errored: {proc.stderr.strip()}")
    return proc.returncode, json.loads(proc.stdout)


def test_pr_mode_flags_head_that_puts_main_file_back_before_merge(tmp_path: Path) -> None:
    repo, merge_ref = _pr_merge_ref(tmp_path, "ci: mechanical repair")
    code, report = run_cli_pr(repo, merge_ref)
    assert code == 1, report
    assert report["kind"] == "pr"
    assert [(f["reason"], f["file"]) for f in report["findings"]] == [("reverted_to_older_version", "a.py")]


def test_pr_mode_revert_acknowledged_in_a_pr_commit_passes(tmp_path: Path) -> None:
    repo, merge_ref = _pr_merge_ref(tmp_path, "fix: drop the guard\n\nContent-Revert: guard() hangs on Windows")
    code, report = run_cli_pr(repo, merge_ref)
    assert code == 0, report
    assert [a["file"] for a in report["acknowledged"]] == ["a.py"]


def test_pr_mode_revert_marker_in_one_commit_does_not_ack_another_file(tmp_path: Path) -> None:
    """A Content-Revert on a commit that never touched a.py cannot approve putting a.py back: that is the
    stale-copy shape (#142) riding in pre-approved."""
    repo, _ = linear_repo(tmp_path, [({"a.py": PY_BASE}, "base"), ({"a.py": GUARDED}, "fix: add the guard")])
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"notes.md": "docs\n"}, "docs: cleanup\n\nContent-Revert: drop the stale notes section")
    commit(repo, {"a.py": PY_BASE, "f.py": "def f():\n    return 1\n"}, "ci: mechanical repair")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"m.py": "def m():\n    return 0\n"}, "main moves on")
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "-m", "Merge feat into main", "feat")
    code, report = run_cli_pr(repo, git(repo, "rev-parse", "HEAD").stdout.strip())
    assert code == 1, report
    assert [(f["reason"], f["file"]) for f in report["findings"]] == [("reverted_to_older_version", "a.py")]
    assert report.get("acknowledged") is None


def test_pr_mode_rejects_a_non_merge_commit(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [({"a.py": PY_BASE}, "base"), ({"a.py": GUARDED}, "fix")])
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--pr-merge", shas[-1]],
        text=True, capture_output=True, check=False,
    )
    assert proc.returncode == 2
    assert "not a two-parent" in proc.stderr


def test_acknowledged_findings_keep_their_type_for_ack_file_entries(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE}, "docs: stale copy"),
    ])
    write(repo, {".gh-batch-merge/integrity-acks.json": json.dumps([
        {"merge": shas[-1], "file": "a.py", "reason": "reviewed: the guard moved to b.py"},
    ])})
    code, report = run_cli(repo, shas[-1])
    assert code == 0, report
    assert [(a["finding"], a["reason"]) for a in report["acknowledged"]] == [
        ("reverted_to_older_version", "reviewed: the guard moved to b.py")
    ]


def run_hook_mode(repo: Path, before: str, remote_branch: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "PRE_COMMIT_REMOTE_BRANCH"}
    if remote_branch is not None:
        env["PRE_COMMIT_REMOTE_BRANCH"] = remote_branch
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--before", before, "--only-when-pushing-to", "main"],
        text=True, capture_output=True, check=False, env=env,
    )


def test_hook_mode_scans_pushes_to_main_and_skips_other_branches(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE}, "docs: stale copy rides along"),
    ])
    assert run_hook_mode(repo, shas[1], "refs/heads/main").returncode == 1
    assert run_hook_mode(repo, shas[1], None).returncode == 1
    skipped = run_hook_mode(repo, shas[1], "refs/heads/feature")
    assert skipped.returncode == 0
    assert "skipped" in skipped.stderr


CSPROJ_BASE = "<Project>\n  <ItemGroup>\n    <Compile Remove=\"A.cs\" />\n    <Compile Remove=\"B.cs\" />\n  </ItemGroup>\n</Project>\n"
TASKS_BASE = "- [ ] T001 first\n- [ ] T002 second\n"


@pytest.mark.parametrize("name,base,merged", [
    ("Shared.Tests.csproj", CSPROJ_BASE, CSPROJ_BASE.replace('    <Compile Remove="B.cs" />\n', "")),
    ("tasks.md", TASKS_BASE, "- [ ] T001 first\n"),
    ("ci.yml", "steps:\n  - run: one\n  - run: two\n", "steps:\n  - run: one\n"),
])
def test_dropped_lines_in_non_code_sources_flagged(tmp_path: Path, name: str, base: str, merged: str) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={name: base},
        main={"notes.txt": "x\n"},
        feat={name: base + ("<!-- feat -->\n" if name.endswith("csproj") else "# feat\n")},
        merged={name: merged},
    )
    code, report = run_cli(repo, merge)
    assert code == 1, report
    assert [f["file"] for f in report["findings"]] == [name]


@pytest.mark.parametrize("name", ["contracts/openapi.json", "artifacts/run/verdict.txt", "Generated/Contracts.g.cs", "logo.svg"])
def test_machine_written_files_are_not_compared(tmp_path: Path, name: str) -> None:
    repo, merge = build_merge(
        tmp_path,
        base={name: "one\ntwo\n"},
        main={"notes.txt": "x\n"},
        feat={name: "one\ntwo\nthree\n"},
        merged={name: "one\n"},
    )
    code, report = run_cli(repo, merge)
    assert code == 0, report
    assert report["findings"] == []


def test_older_version_check_skips_machine_written_files(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"artifacts/bench/verdict.txt": "a\nb\n"}, "base"),
        ({"artifacts/bench/verdict.txt": "a\nb\nc\n"}, "bench run"),
        ({"artifacts/bench/verdict.txt": "a\nb\n"}, "bench run again"),
    ])
    code, report = run_cli(repo, shas[-1])
    assert code == 0, report



def _branch_with_bad_internal_merge(tmp_path: Path, message: str = "chore: merge main") -> tuple[Path, str]:
    """A branch whose own merge of main drops csproj lines, then a clean merge preview of it into main."""
    repo = tmp_path / "inner"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"Shared.csproj": CSPROJ_BASE}, "base")
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"Shared.csproj": CSPROJ_BASE.replace("</ItemGroup>", '    <Compile Remove="C.cs" />\n  </ItemGroup>')}, "feat: exclude C")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"Shared.csproj": CSPROJ_BASE.replace("</ItemGroup>", '    <Compile Remove="D.cs" />\n  </ItemGroup>'), "m.py": "def m():\n    return 0\n"}, "main: exclude D")
    git(repo, "checkout", "-q", "feat")
    git(repo, "merge", "-q", "--no-commit", "main", check=False)
    write(repo, {"Shared.csproj": CSPROJ_BASE})
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    git(repo, "checkout", "-q", "main")
    commit(repo, {"other.py": "def o():\n    return 1\n"}, "main moves on")
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "-m", "preview", "feat", check=False)
    return repo, git(repo, "rev-parse", "HEAD").stdout.strip()


def test_pr_mode_flags_a_bad_hand_merge_inside_the_branch(tmp_path: Path) -> None:
    repo, preview = _branch_with_bad_internal_merge(tmp_path)
    code, report = run_cli_pr(repo, preview)
    assert code == 1, report
    [inner] = report["branch_merges"]
    assert [f["file"] for f in inner["findings"]] == ["Shared.csproj"]


def test_pr_mode_branch_merge_can_be_acknowledged_in_the_pr(tmp_path: Path) -> None:
    repo, preview = _branch_with_bad_internal_merge(
        tmp_path, "chore: merge main\n\nContent-Revert: C and D were dropped on purpose"
    )
    inner_sha = git(repo, "rev-parse", "feat").stdout.strip()
    write(repo, {".gh-batch-merge/integrity-acks.json": json.dumps([
        {"merge": inner_sha, "file": "Shared.csproj", "reason": "C and D were dropped on purpose"},
    ])})
    code, report = run_cli_pr(repo, preview)
    assert code == 0, report
    assert [a["finding"] for a in report["branch_merges"][0]["acknowledged"]] == ["dropped_lines"]
    assert [a["finding"] for a in report["acknowledged"]] == ["reverted_to_older_version"]


def test_failure_names_the_fix_on_stderr(tmp_path: Path) -> None:
    repo, shas = linear_repo(tmp_path, [
        ({"a.py": PY_BASE}, "base"),
        ({"a.py": GUARDED}, "fix: add the guard"),
        ({"a.py": PY_BASE}, "docs: stale copy"),
    ])
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--merge", shas[-1]], text=True, capture_output=True, check=False
    )
    assert proc.returncode == 1
    assert "a.py: reverted_to_older_version" in proc.stderr
    assert "Content-Revert: <why>" in proc.stderr


JOURNEY_GATE_TESTS = """using Xunit;
using Xunit;

namespace SampleApp.Tests.Smoke;

[Collection("ProcessGlobalState")]
public class WorkflowReplayTests
{
    private static readonly string[] Journeys =
    [
        "create-item-round-trip",
        "counter-increment-press",
    ];

    public static IEnumerable<object[]> ReplayCases() => Journeys.Select(journey => new object[] { journey });

    [Theory]
    [MemberData(nameof(ReplayCases))]
    public async Task Clean_journeys_replay_with_no_failing_steps(string journey)
    {
        await JourneyGate.RunAsync(journey);
    }

    [Fact]
    public void Hard_gated_journeys_have_empty_known_gaps()
    {
        foreach (var journey in Journeys)
        {
            var path = JourneyGate.KnownGapsPath(journey);
            Assert.True(File.Exists(path), $"{journey} needs a known-gaps file.");
        }
    }
}
"""
JOURNEY_GATE_TESTS_PATH = "tests/Port.Tests/Preflight/WorkflowReplayTests.cs"
REMEDY_NAMED = (
    "dropped test methods: Hard_gated_journeys_have_empty_known_gaps (WorkflowReplayTests.cs); "
    "restore them or record a reviewed entry in .gh-batch-merge/integrity-acks.json"
)


def journey_gate_merge(tmp_path: Path, merged: str) -> tuple[Path, str]:
    return build_merge(
        tmp_path,
        base={JOURNEY_GATE_TESTS_PATH: JOURNEY_GATE_TESTS},
        main={"notes.txt": "x\n"},
        feat={JOURNEY_GATE_TESTS_PATH: JOURNEY_GATE_TESTS.replace("using Xunit;", "using Xunit;\nusing System.IO;")},
        merged={JOURNEY_GATE_TESTS_PATH: merged},
    )


def run_explain(repo: Path, merge: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--merge", merge], text=True, capture_output=True, check=False
    )


def test_dropped_xunit_test_method_is_named_in_the_remedy(tmp_path: Path) -> None:
    fact = JOURNEY_GATE_TESTS.index("    [Fact]")
    tail = JOURNEY_GATE_TESTS.index("    }\n}\n")
    merged = JOURNEY_GATE_TESTS[:fact].rstrip("\n") + "\n" + JOURNEY_GATE_TESTS[tail + len("    }\n"):]
    repo, merge = journey_gate_merge(tmp_path, merged)
    proc = run_explain(repo, merge)
    assert proc.returncode == 1
    report = json.loads(proc.stdout)
    assert report["findings"][0]["dropped_tests"] == ["Hard_gated_journeys_have_empty_known_gaps"]
    assert REMEDY_NAMED in proc.stderr
    assert "restore the dropped lines" not in proc.stderr


def test_dropped_theory_member_is_named_alongside_fact(tmp_path: Path) -> None:
    merged = JOURNEY_GATE_TESTS[: JOURNEY_GATE_TESTS.index("    [Theory]")].rstrip("\n") + "\n}\n"
    repo, merge = journey_gate_merge(tmp_path, merged)
    proc = run_explain(repo, merge)
    assert proc.returncode == 1
    assert (
        "dropped test methods: Clean_journeys_replay_with_no_failing_steps, "
        "Hard_gated_journeys_have_empty_known_gaps (WorkflowReplayTests.cs); "
    ) in proc.stderr


def test_dropped_non_test_method_keeps_the_generic_remedy(tmp_path: Path) -> None:
    merged_cs = CS_BASE.replace("    public int Beta()\n    {\n        return 2;\n    }\n", "")
    repo, merge = build_merge(
        tmp_path,
        base={"Svc.cs": CS_BASE},
        main={"notes.txt": "x\n"},
        feat={"Svc.cs": "// feat\n" + CS_BASE},
        merged={"Svc.cs": merged_cs},
    )
    proc = run_explain(repo, merge)
    assert proc.returncode == 1
    assert "fix: restore the dropped lines, or record a reviewed entry in .gh-batch-merge/integrity-acks.json" in proc.stderr
    assert "dropped test methods" not in proc.stderr
    assert "dropped_tests" not in json.loads(proc.stdout)["findings"][0]


def run_octopus_scan(repo: Path, before: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--octopus-before", before],
        text=True, capture_output=True, check=False,
    )


def build_branches(tmp_path: Path, count: int) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"base.txt": "base\n"}, "base")
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    for index in range(count):
        git(repo, "checkout", "-q", "-b", f"side{index}", base)
        commit(repo, {f"side{index}.txt": f"{index}\n"}, f"side{index}")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"main.txt": "main\n"}, "main")
    return repo, base


def test_octopus_scan_flags_a_three_parent_merge(tmp_path: Path) -> None:
    repo, base = build_branches(tmp_path, 2)
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "side0", "side1")
    proc = run_octopus_scan(repo, base)
    assert proc.returncode == 1
    assert "octopus merge (3 parents)" in proc.stderr
    assert "sequential two-parent merges" in proc.stderr


def test_octopus_scan_passes_sequential_two_parent_merges(tmp_path: Path) -> None:
    repo, base = build_branches(tmp_path, 2)
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "side0")
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "side1")
    assert run_octopus_scan(repo, base).returncode == 0


def test_octopus_scan_ignores_merges_already_in_the_base(tmp_path: Path) -> None:
    repo, base = build_branches(tmp_path, 2)
    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "side0", "side1")
    pushed = git(repo, "rev-parse", "HEAD").stdout.strip()
    commit(repo, {"after.txt": "x\n"}, "after")
    assert run_octopus_scan(repo, pushed).returncode == 0


def test_pr_preview_base_catches_dropped_lines_and_passes_clean_branch(tmp_path: Path) -> None:
    repo = tmp_path / "preview"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"a.py": "def f():\n    x = 1\n    return x\n"}, "base")
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"b.py": "def g():\n    return 2\n"}, "feat add")
    git(repo, "checkout", "-q", "main")
    commit(repo, {"a.py": "def f():\n    x = 1\n    y = 2\n    return x + y\n"}, "main edit")
    git(repo, "checkout", "-q", "feat")
    proc_clean = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--pr-preview-base", "main"],
        text=True, capture_output=True, check=False,
    )
    assert proc_clean.returncode == 0, proc_clean.stderr

    git(repo, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "-s", "ours", "main")
    proc_drop = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--pr-preview-base", "main"],
        text=True, capture_output=True, check=False,
    )
    assert proc_drop.returncode == 1
    assert "dropped_lines" in proc_drop.stderr
