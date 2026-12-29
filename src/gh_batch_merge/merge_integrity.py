from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

try:
    import yaml as _yaml
except ImportError:
    _yaml = None
from gh_batch_merge.config import load_config

_RESOLVE_PR_HEAD_RE, ACKS_PATH = re.compile(r"[0-9a-f]{40}"), load_config().acks_path
SUFFIXES = (".py", ".cs", ".csproj", ".props", ".targets", ".xaml", ".axaml", ".ps1", ".sh", ".sql", ".rs", ".toml", ".yml", ".yaml", ".md", ".mjs", ".ts", ".js")
EXCLUDED_SUFFIXES, EXCLUDED_PREFIXES = (".g.cs",), ("artifacts/",)
SQUASH_SUBJECT_RE, SQUASH_COMMITTER_EMAIL = re.compile(r"\(#(\d+)\)$"), "noreply@github.com"
REVERT_ACK_RE = re.compile(r'^\s*(This reverts commit [0-9a-f]{7,40}|Content-Revert:[ \t]*\S.*|Revert ".+")\s*$', re.MULTILINE)
OLDER_VERSION_WINDOW_DAYS, PATHS_PER_LOG_CALL = 180, 200
TEST_ATTRIBUTE_RE, METHOD_NAME_RE = re.compile(r"^\[(?:\w+\.)*\w*(?:Fact|Theory)\w*(?:\(.*\))?\]$"), re.compile(r"(\w+)\s*\(")
FIXES = {"reverted_to_older_version": "keep the newer version of the file; if the revert is deliberate, add a line 'Content-Revert: <why>' to the message of the commit that performs the revert", "dropped_lines": "restore the dropped lines, or record a reviewed entry in " + ACKS_PATH, "stale_branch_overwrite": "rebase the branch onto main and keep main's change", "stale_branch_resurrection": "rebase the branch onto main and drop the lines main removed"}
WARNING_TEXT = {"conflict_side_dropped": "a conflict was resolved by keeping one side; check the lines the other side lost"}
def is_checked_source(path: str) -> bool:
    return path.endswith(SUFFIXES) and not path.endswith(EXCLUDED_SUFFIXES) and not path.startswith(EXCLUDED_PREFIXES)
def _git_proc(repo: Path, *args: str, timeout: int = 60, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], text=True, encoding="utf-8", errors="replace", capture_output=True, check=check, timeout=timeout)
def git(repo: Path, *args: str) -> str:
    return _git_proc(repo, *args, check=True).stdout
def present(repo: Path, rev: str, paths: list[str]) -> set[str]:
    return set(filter(None, git(repo, "ls-tree", "-r", "-z", "--name-only", rev, "--", *paths).split("\0"))) if paths else set()
def significant_lines(source: str) -> Counter:
    return Counter(s for line in source.splitlines() if (s := line.strip()) and not s.startswith(("#", "//", "<<<<<<<", "=======", ">>>>>>>")))
def split_conflicts(source: str) -> tuple[str, list[tuple[str, str]]]:
    outside, hunks, side, ours, theirs = [], [], None, [], []
    for line in source.splitlines():
        if side is None:
            if line.startswith("<<<<<<< "):
                side, ours, theirs = "ours", [], []
            else:
                outside.append(line)
        elif line.startswith("||||||| "):
            side = "base"
        elif line == "=======":
            side = "theirs"
        elif line.startswith(">>>>>>> "):
            hunks.append(("\n".join(ours), "\n".join(theirs)))
            side = None
        elif side == "ours":
            ours.append(line)
        elif side == "theirs":
            theirs.append(line)
    return "\n".join(outside), hunks
def dropped_test_methods(auto_src: str, dropped: Counter) -> list[str]:
    remaining, names, lines = Counter(dropped), [], [l.strip() for l in auto_src.splitlines()]
    for i, line in enumerate(lines):
        if TEST_ATTRIBUTE_RE.match(line):
            for sig in lines[i + 1:]:
                if not sig or sig.startswith(("//", "[")): continue
                if (m := METHOD_NAME_RE.search(sig)) and remaining[sig] > 0:
                    remaining[sig] -= 1
                    names.append(m.group(1))
                break
    return names
def expected_lines(auto_src: str, actual: Counter) -> Counter:
    outside, hunks = split_conflicts(auto_src)
    expected = significant_lines(outside)
    spare = actual - expected
    for ours_src, theirs_src in hunks:
        ours, theirs = significant_lines(ours_src), significant_lines(theirs_src)
        has_o, has_t = bool(ours) and not (ours - spare), bool(theirs) and not (theirs - spare)
        keep = (ours | theirs) if (has_o and has_t) else (ours if has_o else (theirs if has_t else ours + theirs))
        expected += keep
        spare = spare - keep
    return expected
def line_drops(repo: Path, merge: str, parents: list[str], paths: list[str], warnings: list[dict] | None = None) -> list[dict]:
    if len(parents) != 2: return []
    proc = _git_proc(repo, "merge-tree", "--write-tree", "-z", parents[0], parents[1])
    if not (auto_tree := proc.stdout.split("\0")[0].strip()): raise ValueError(f"merge-tree failed (exit {proc.returncode}): {proc.stderr.strip()[:200]}")
    findings: list[dict] = []
    for path in paths:
        try:
            auto_src, actual_src = git(repo, "show", f"{auto_tree}:{path}"), git(repo, "show", f"{merge}:{path}")
        except subprocess.CalledProcessError:
            print(f"merge_integrity: warning: could not read {path} in {auto_tree} or {merge}; skipped from comparison", file=sys.stderr)
            continue
        actual = significant_lines(actual_src)
        if _yaml is not None and path.endswith((".yml", ".yaml")):
            try:
                if list(_yaml.safe_load_all(auto_src)) == list(_yaml.safe_load_all(actual_src)): continue
            except _yaml.YAMLError: pass
        dropped = expected_lines(auto_src, actual) - actual
        if not dropped and warnings is not None and (side_lost := sorted((significant_lines(auto_src) - actual).elements())):
            warnings.append({"reason": "conflict_side_dropped", "merge": merge, "file": path, "missing_count": len(side_lost), "sample": side_lost[:15]})
        if dropped:
            ordered = sorted(dropped.elements())
            finding: dict = {"reason": "dropped_lines", "merge": merge, "file": path, "missing_count": len(ordered), "sample": ordered[:15]}
            if tests := (dropped_test_methods(auto_src, dropped) if path.endswith(".cs") else []):
                finding["dropped_tests"] = tests
            findings.append(finding)
    return findings
def merge_base(repo: Path, a: str, b: str) -> str | None:
    try: return git(repo, "merge-base", a, b).strip() or None
    except subprocess.CalledProcessError: return None
def _merge_file(base_src: str, ours_src: str, theirs_src: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root, paths = Path(tmp), {}
        for name, src in (("base", base_src), ("ours", ours_src), ("theirs", theirs_src)):
            (p := root / name).write_text(src, encoding="utf-8")
            paths[name] = str(p)
        proc = subprocess.run(["git", "merge-file", "-p", paths["base"], paths["ours"], paths["theirs"]], text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=60)
    if proc.returncode < 0 or (proc.returncode > 0 and not proc.stdout): raise ValueError(f"git merge-file failed (exit {proc.returncode}): {proc.stderr.strip()[:200]}")
    return proc.stdout
def stale_branch_drops(repo: Path, main_parent: str, head: str, paths: list[str], landed_commit: str | None = None) -> list[dict]:
    if (base := merge_base(repo, main_parent, head)) is None or base == main_parent: return []
    findings: list[dict] = []
    for path in paths:
        try:
            base_src, main_src, head_src = git(repo, "show", f"{base}:{path}"), git(repo, "show", f"{main_parent}:{path}"), git(repo, "show", f"{head}:{path}")
        except subprocess.CalledProcessError: continue
        if base_src == main_src == head_src: continue
        _, hunks = split_conflicts(_merge_file(base_src, main_src, head_src))
        main_lines, actual = significant_lines(main_src), significant_lines(head_src)
        missing_ms, resurrected_ms = main_lines - actual, (significant_lines(base_src) & actual) - main_lines
        if landed_commit is not None:
            try:
                landed_lines = significant_lines(git(repo, "show", f"{landed_commit}:{path}"))
            except subprocess.CalledProcessError:
                try:
                    git(repo, "cat-file", "-e", f"{landed_commit}:{path}")
                except subprocess.CalledProcessError: continue
                raise
            missing_ms, resurrected_ms = missing_ms - landed_lines, resurrected_ms & (landed_lines - main_lines)
        missing_main, resurrected = sorted(missing_ms.elements()), sorted(resurrected_ms.elements())
        if missing_main and hunks:
            findings.append({"reason": "stale_branch_overwrite", "file": path, "conflict_hunks": len(hunks), "missing_count": len(missing_main), "sample": [l[:60] for l in missing_main[:4]]})
        elif resurrected:
            findings.append({"reason": "stale_branch_resurrection", "file": path, "resurrected_count": len(resurrected), "sample": [l[:60] for l in resurrected[:4]]})
    return findings
def _blob(repo: Path, rev: str, path: str) -> str | None:
    proc = _git_proc(repo, "rev-parse", "--verify", "-q", f"{rev}:{path}")
    return proc.stdout.strip() if proc.returncode == 0 else None
def earlier_versions(repo: Path, rev: str, paths: list[str]) -> dict[str, list[tuple[str, str]]]:
    since = int(git(repo, "log", "-1", "--format=%ct", rev).strip()) - OLDER_VERSION_WINDOW_DAYS * 86400
    versions: dict[str, list[tuple[str, str]]] = {p: [] for p in paths}
    for start in range(0, len(paths), PATHS_PER_LOG_CALL):
        sha = ""
        for line in git(repo, "-c", "core.quotePath=false", "log", f"--since={since}", "--format=commit %H", "--raw", "--no-abbrev", "--no-renames", rev, "--", *paths[start : start + PATHS_PER_LOG_CALL]).splitlines():
            if line.startswith("commit "):
                sha = line.split()[1]
            elif line.startswith(":") and "\t" in line:
                meta, path = line.split("\t", 1)
                if path in versions and set(old_blob := meta.split()[2]) != {"0"}:
                    versions[path].append((sha, old_blob))
    return versions
def _undone_commit(repo: Path, parent: str, path: str, new_blob: str, earlier: list[tuple[str, str]]) -> str | None:
    current = _blob(repo, parent, path)
    return None if current is None or current == new_blob else next((sha for sha, old in earlier if old == new_blob), None)
def _was_itself_a_revert(repo: Path, sha: str, path: str) -> bool:
    if (new_blob := _blob(repo, sha, path)) is None: return False
    try:
        parent = git(repo, "rev-parse", "--verify", f"{sha}^").strip()
    except subprocess.CalledProcessError: return False
    return _undone_commit(repo, parent, path, new_blob, earlier_versions(repo, parent, [path])[path]) is not None
def older_version_reverts(repo: Path, parent: str, commit: str, floor: str | None = None) -> list[dict]:
    if not (changed := [p for p in git(repo, "diff", "--name-only", "--no-renames", "-z", "--diff-filter=M", parent, commit).split("\0") if p and is_checked_source(p)]): return []
    earlier, findings = earlier_versions(repo, parent, changed), []
    for path in changed:
        new_blob = _blob(repo, commit, path)
        undone = _undone_commit(repo, parent, path, new_blob, earlier[path]) if new_blob else None
        if undone is None or (floor is not None and _git_proc(repo, "merge-base", "--is-ancestor", undone, floor).returncode != 0) or _was_itself_a_revert(repo, undone, path): continue
        if lost := significant_lines(git(repo, "show", f"{parent}:{path}")) - significant_lines(git(repo, "show", f"{commit}:{path}")):
            ordered = sorted(lost.elements())
            findings.append({"reason": "reverted_to_older_version", "merge": commit, "file": path, "undoes": git(repo, "log", "-1", "--format=%h %s", undone).strip(), "later_changes_undone": [s for s, _ in earlier[path]].index(undone), "missing_count": len(ordered), "sample": ordered[:15]})
    return findings
def _revert_ack(messages: str) -> str | None:
    return m.group(1).strip() if (m := REVERT_ACK_RE.search(messages)) else None
def _branch_revert_acks(repo: Path, base: str, head: str) -> dict[str, str]:
    acks: dict[str, str] = {}
    for sha in git(repo, "rev-list", f"{base}..{head}").split():
        if not (ack := _revert_ack(git(repo, "log", "-1", "--format=%B", sha))) or not (parents := git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]): continue
        files = git(repo, "-c", "core.quotePath=false", *(["diff-tree", "-z", "--no-commit-id", "--name-only", "-r", "--no-renames", sha] if len(parents) == 1 else ["diff", "--name-only", "--no-renames", "-z", f"{sha}^1", sha])).split("\0")
        for p in filter(None, files):
            acks.setdefault(p, f"commit message: {ack}")
    return acks
def first_parent_commits_in_range(repo: Path, before: str, head: str = "HEAD") -> list[str]:
    return [s for s in git(repo, "rev-list", "--reverse", "--first-parent", "--no-merges", f"{before}..{head}").split() if s]
def merges_in_range(repo: Path, before: str, head: str = "HEAD") -> list[str]:
    return [s for s in git(repo, "rev-list", "--merges", f"{before}..{head}").split() if s]
def octopus_merges(repo: Path, before: str, head: str = "HEAD") -> list[tuple[str, int]]:
    return [(r[0], len(r) - 1) for line in git(repo, "rev-list", "--merges", "--parents", f"{before}..{head}").splitlines() if len(r := line.split()) > 3]
def commit_meta(repo: Path, sha: str) -> tuple[str, str]:
    subject, _, email = git(repo, "log", "-1", "--format=%s%x00%ce", sha).partition("\0")
    return subject, email.strip()
def squash_pr_number(repo: Path, sha: str) -> int | None:
    if len(git(repo, "rev-list", "--parents", "-n", "1", sha).split()) == 2:
        subject, email = commit_meta(repo, sha)
        if (m := SQUASH_SUBJECT_RE.search(subject)) and email == SQUASH_COMMITTER_EMAIL: return int(m.group(1))
    return None
def squash_commits_in_range(repo: Path, before: str, head: str = "HEAD") -> list[str]:
    return [s for s in git(repo, "rev-list", "--no-merges", f"{before}..{head}").split() if squash_pr_number(repo, s) is not None]
def gh_bin() -> str:
    return os.environ.get("MERGE_INTEGRITY_GH", "gh")
def resolve_pr_head(repo: Path, pr_number: int) -> tuple[str | None, str | None, str | None]:
    proc = subprocess.run([gh_bin(), "pr", "view", str(pr_number), "--json", "headRefOid,state"], cwd=repo, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=60)
    if proc.returncode != 0: return None, None, f"gh pr view {pr_number} failed: {proc.stderr.strip()[:160]}"
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = None
    if not isinstance(payload, dict): return None, None, f"gh pr view {pr_number} returned unparseable output: {proc.stdout.strip()[:160]}"
    oid, state = str(payload.get("headRefOid") or ""), str(payload.get("state") or "") or None
    if not _RESOLVE_PR_HEAD_RE.fullmatch(oid): return None, state, f"gh pr view {pr_number} returned no headRefOid"
    try:
        git(repo, "cat-file", "-e", f"{oid}^{{commit}}")
    except subprocess.CalledProcessError:
        if (fetch := _git_proc(repo, "fetch", "-q", "origin", oid)).returncode != 0: return None, state, f"head {oid[:12]} of PR {pr_number} is not fetchable: {fetch.stderr.strip()[:160]}"
    return oid, state, None
def check(repo: Path, merge: str, *, pr_merge: bool = False, floor: str | None = None) -> dict:
    git(repo, "rev-parse", "--verify", "--end-of-options", f"{merge}^{{commit}}")
    _, *parents = git(repo, "rev-list", "--parents", "-n", "1", merge).split()
    messages, pr_number, hand_edit, branch_acks = git(repo, "log", "-1", "--format=%B", merge), None if pr_merge else squash_pr_number(repo, merge), False, {}
    if pr_merge:
        if len(parents) != 2: raise ValueError(f"{merge} is not a two-parent merge commit (expected a PR merge ref)")
        branch_acks = _branch_revert_acks(repo, parents[0], parents[1])
    elif pr_number is not None:
        head_sha, state, error = resolve_pr_head(repo, pr_number)
        if state in {"OPEN", "CLOSED"}:
            print(f"merge_integrity: note: PR #{pr_number} is {state}, not merged; treating {merge[:12]} as a hand edit, not a squash", file=sys.stderr)
            hand_edit, pr_number = True, None
        elif head_sha is None:
            print(f"merge_integrity: warning: {error}", file=sys.stderr)
            return {"merge": merge, "parents": parents, "kind": "squash", "pr": pr_number, "findings": [], "skipped": error}
        else:
            branch_acks, parents = _branch_revert_acks(repo, parents[0], head_sha), [parents[0], head_sha]
    elif len(parents) > 2:
        raise ValueError(f"{merge} is an octopus merge; only two-parent merges are checked")
    findings, warnings = [], []
    if len(parents) == 2:
        targets = sorted(present(repo, merge, [f for f in {f for p in parents for f in git(repo, "diff", "--name-only", "--no-renames", "-z", p, merge).split("\0") if f} if is_checked_source(f)]))
        findings.extend(line_drops(repo, merge, parents, targets, warnings))
        if pr_number is not None or pr_merge:
            findings.extend(stale_branch_drops(repo, parents[0], parents[1], targets, landed_commit=merge))
    if pr_number is not None or pr_merge or len(parents) == 1:
        findings.extend(older_version_reverts(repo, parents[0], merge, floor=floor))
    accepted, kept, ack = [], [], _revert_ack(messages)
    for f in findings:
        if f["reason"] == "reverted_to_older_version" and (reason := (f"commit message: {ack}" if ack else branch_acks.get(f["file"]))):
            accepted.append({**f, "finding": f["reason"], "reason": reason})
        else:
            kept.append(f)
    acknowledged = acknowledged_for(repo, merge)
    accepted += [{**f, "finding": f["reason"], "reason": acknowledged[f["file"]]} for f in kept if f["file"] in acknowledged]
    report: dict = {"merge": merge, "parents": parents, "findings": [f for f in kept if f["file"] not in acknowledged]}
    if warnings := [w for w in warnings if w["file"] not in acknowledged]:
        report["warnings"] = warnings
    if pr_merge:
        report["kind"] = "pr"
    elif pr_number is not None:
        report.update(kind="squash", pr=pr_number)
    elif hand_edit:
        report.update(kind="not-a-squash", pr=int(SQUASH_SUBJECT_RE.search(commit_meta(repo, merge)[0]).group(1)))
    elif len(parents) == 1:
        report["kind"] = "commit"
    if accepted:
        report["acknowledged"] = accepted
    return report
def acknowledged_for(repo: Path, merge: str) -> dict[str, str]:
    path = repo / ACKS_PATH
    if not path.is_file(): return {}
    sha = git(repo, "rev-parse", "--verify", "--end-of-options", f"{merge}^{{commit}}").strip()
    return {e["file"]: e["reason"] for e in json.loads(path.read_text(encoding="utf-8")) if len(e.get("merge", "")) >= 12 and sha.startswith(e["merge"]) and e.get("reason", "").strip()}
def explain(report: dict) -> None:
    for w in report.get("warnings", []):
        added_by = f" (added by {'; '.join(w['added_by'])})" if w.get("added_by") else ""
        where, detail = f"{report['merge'][:12]} {w['file']}", f"{w['reason']}: {w['missing_count']} line(s){added_by}; {WARNING_TEXT[w['reason']]}"
        print(f"::warning title=merge integrity::{where} {detail}" if os.environ.get("GITHUB_ACTIONS") else f"merge_integrity: warning: {where} {detail}", file=sys.stderr)
    for f in report["findings"]:
        undoes = f" (undoes {f['undoes']})" if f.get("undoes") else ""
        fix = f"dropped test methods: {', '.join(f['dropped_tests'])} ({Path(f['file']).name}); restore them or record a reviewed entry in {ACKS_PATH}" if f.get("dropped_tests") else FIXES.get(f["reason"], "review the change")
        print(f"merge_integrity: {report['merge'][:12]} {f['file']}: {f['reason']}{undoes}; fix: {fix}", file=sys.stderr)
    for inner in report.get("branch_merges", []):
        explain(inner)
def _scan_range(repo: Path, base: str) -> list[dict]:
    squashes = squash_commits_in_range(repo, base)
    reports = [check(repo, m) for m in merges_in_range(repo, base)] + [check(repo, s) for s in squashes]
    return [*reports, *(r for sha in first_parent_commits_in_range(repo, base) if sha not in squashes and ((r := check(repo, sha, floor=base))["findings"] or r.get("acknowledged") or r.get("warnings")))]
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check merge commits and squash merges for dropped content.")
    for flag, kw in (("--repo", {"required": True, "type": Path}), ("--merge", {}), ("--before", {}), ("--pr-merge", {}), ("--pr-preview-base", {}), ("--only-when-pushing-to", {"metavar": "BRANCH"}), ("--octopus-before", {"metavar": "BASE"})):
        parser.add_argument(flag, **kw)
    args = parser.parse_args(argv)
    global ACKS_PATH
    ACKS_PATH = load_config(args.repo).acks_path
    FIXES["dropped_lines"] = "restore the dropped lines, or record a reviewed entry in " + ACKS_PATH
    if args.octopus_before:
        try:
            octopus = octopus_merges(args.repo, args.octopus_before)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            print(f"merge_integrity: {exc}", file=sys.stderr)
            return 2
        for sha, parents in octopus:
            print(f"merge_integrity: {sha[:12]} is an octopus merge ({parents} parents); only two-parent merges can be checked; fix: replace it with sequential two-parent merges, or rebase so each branch is merged separately", file=sys.stderr)
        return 1 if octopus else 0
    if args.only_when_pushing_to and (rb := os.environ.get("PRE_COMMIT_REMOTE_BRANCH")) and rb != f"refs/heads/{args.only_when_pushing_to}":
        print(f"merge_integrity: skipped: pushing to {rb}, not {args.only_when_pushing_to}", file=sys.stderr)
        return 0
    if sum(bool(m) for m in (args.merge, args.before, args.pr_merge, args.pr_preview_base)) != 1:
        parser.error("exactly one of --merge, --before, --pr-merge or --pr-preview-base is required")
    try:
        if args.pr_preview_base:
            if (bc := _git_proc(args.repo, "rev-parse", "--verify", "--quiet", f"{args.pr_preview_base}^{{commit}}", timeout=30)).returncode != 0: return 0
            base_sha, reports, head_sha = bc.stdout.strip(), _scan_range(args.repo, bc.stdout.strip()), git(args.repo, "rev-parse", "HEAD").strip()
            if _git_proc(args.repo, "merge-base", "--is-ancestor", head_sha, base_sha, timeout=30).returncode != 0:
                if (mt := _git_proc(args.repo, "merge-tree", "--write-tree", base_sha, head_sha, timeout=120)).returncode == 0 and (ct := _git_proc(args.repo, "commit-tree", mt.stdout.splitlines()[0].strip(), "-p", base_sha, "-p", head_sha, "-m", "merge-integrity-preview", timeout=30)).returncode == 0:
                    reports.append(check(args.repo, ct.stdout.strip(), pr_merge=True))
                elif mt.returncode == 1:
                    print("merge_integrity: note: merge preview has conflicts; skipped preview check", file=sys.stderr)
        elif args.before:
            reports = _scan_range(args.repo, args.before)
        elif args.pr_merge:
            reports = [check(args.repo, args.pr_merge, pr_merge=True)]
            reports[0]["branch_merges"] = [r for r in (check(args.repo, s) for s in merges_in_range(args.repo, *reports[0]["parents"])) if r["findings"] or r.get("acknowledged") or r.get("warnings")]
        else:
            reports = [check(args.repo, args.merge)]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError) as exc:
        print(f"merge_integrity: {exc}", file=sys.stderr)
        return 2
    for r in reports:
        explain(r)
    print(json.dumps(reports if (args.before or args.pr_preview_base) else reports[0], indent=2))
    return 1 if any(r["findings"] or r.get("skipped") or any(i["findings"] for i in r.get("branch_merges", [])) for r in reports) else 0
if __name__ == "__main__": raise SystemExit(main())
