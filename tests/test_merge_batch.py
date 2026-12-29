from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from gh_batch_merge import _pr_body as pr_body_lint
from gh_batch_merge import auto_merge as am
from gh_batch_merge import merge_batch as mb

REPO = "o/r"
NOW = time.time()


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class FakeGh:
    def __init__(self) -> None:
        self.prs: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.calls: list[list[str]] = []
        self.dispatched: list[list[str]] = []

    def add(self, number: int, head: str, *, ref: str = "", labels=(), title: str = "", state: str = "open", body: str = "", merged: bool = False, created: float = NOW) -> None:
        self.prs[number] = {"number": number, "state": state, "title": title or f"PR {number}", "body": body, "head": {"sha": head, "ref": ref or f"pr{number}"},
                            "labels": [{"name": n} for n in labels], "merged_at": iso(NOW) if merged else None, "created_at": iso(created)}

    def labels(self, number: int) -> set[str]:
        return {lb["name"] for lb in self.prs[number]["labels"]}

    def mutations(self) -> list[list[str]]:
        return [c for c in self.calls if "-X" in c or c[0] == "workflow"]

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        if args[0] == "workflow":
            self.dispatched.append(args)
            return ""
        path = next(a for a in args if a.startswith("repos/"))
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        fields = {}
        for i, a in enumerate(args):
            if a == "-f":
                key, _, value = args[i + 1].partition("=")
                fields[key] = value
        bare = path.split("?")[0]
        parts = bare.split("/")
        if bare == f"repos/{REPO}/pulls" and method == "GET":
            return json.dumps(sorted(self.prs.values(), key=lambda p: -p["number"]))
        if bare == f"repos/{REPO}/pulls" and method == "POST":
            number = max(self.prs, default=100) + 1
            self.add(number, "c" * 40, ref=fields["head"], title=fields["title"], body=fields["body"])
            return json.dumps({"number": number})
        if parts[3] == "pulls":
            number = int(parts[4])
            if method == "PATCH":
                self.prs[number]["state"] = fields["state"]
                return "{}"
            return json.dumps(self.prs[number])
        number = int(parts[4])
        if parts[3] == "issues" and parts[5] == "labels":
            if method == "POST":
                if fields.get("labels[]") not in self.labels(number):
                    self.prs[number]["labels"].append({"name": fields["labels[]"]})
            else:
                self.prs[number]["labels"] = [lb for lb in self.prs[number]["labels"] if lb["name"] != parts[6]]
            return "[]"
        if parts[3] == "issues" and parts[5] == "comments":
            if method == "POST":
                self.comments.setdefault(number, []).append(fields["body"])
                return "{}"
            return json.dumps([{"body": b} for b in self.comments.get(number, [])])
        raise AssertionError(f"unexpected gh call: {args}")


@pytest.fixture
def repo(tmp_path: Path):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(work, "config", "user.email", "dev@example.test")
    git(work, "config", "user.name", "Dev")
    (work / "README.md").write_text("base\n")
    (work / "python_prod").mkdir()
    (work / "python_prod" / "a.py").write_text("a = 0\n")
    (work / "python_prod" / "b.py").write_text("b = 0\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "base")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    return work, origin


def open_pr(work: Path, number: int, files: dict[str, str], title: str | None = None) -> str:
    git(work, "checkout", "-q", "-B", f"pr{number}", "origin/main")
    for path, content in files.items():
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", title or f"change {number}")
    sha = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", "origin", f"HEAD:refs/pull/{number}/head")
    git(work, "checkout", "-q", "--detach", "origin/main")
    return sha


def main_sha(origin: Path) -> str:
    return git(origin, "rev-parse", "refs/heads/main")


def unit(number: int, files: tuple[str, ...], kind: str = "merge", labels: tuple[str, ...] = (), stacked: bool = False, head: str = "f" * 40, heavy_pending: bool = True) -> mb.Unit:
    return mb.Unit(number, head, f"PR {number}", labels, am.Action(kind, "r", number), files, stacked, heavy_pending)


def test_mode_defaults_and_forged_values_are_off():
    assert mb.resolve_mode(None) == "shadow"
    assert mb.resolve_mode("canary") == "canary"
    assert mb.resolve_mode("off") == "off"
    assert mb.resolve_mode("forged") == "off"
    assert mb.resolve_mode("", None) == "off"
    assert mb.resolve_mode("canary", "bogus") == "off"
    assert mb.resolve_mode("off", "shadow") == "shadow"


def test_max_batch_is_clamped():
    assert mb.resolve_max_batch(None) == 3
    assert mb.resolve_max_batch("9") == 5
    assert mb.resolve_max_batch("0") == 2
    assert mb.resolve_max_batch("x") == 3


def test_overlapping_files_are_never_batched_together():
    members, excluded = mb.select_batch(
        [unit(1, ("python_prod/a.py",)), unit(2, ("python_prod/a.py",))], max_batch=3)
    assert [m.number for m in members] == [1]
    assert any(e.number == 2 and e.reason.startswith("file overlap") for e in excluded)


def test_stacks_holds_drafts_solo_green_heavy_and_unknown_scope_are_excluded(monkeypatch):
    from gh_batch_merge import _scope
    _scope.register_scope_selector(None, is_known_path=lambda p: not p.endswith(".bin"))
    try:
        members, excluded = mb.select_batch([
            unit(1, ("python_prod/a.py",), stacked=True),
            unit(2, ("python_prod/b.py",), kind="hold"),
            unit(3, ("python_prod/a.py",), kind="skip"),
            unit(4, ("zz/unknown.bin",)),
            unit(5, ("docs/five.md",), labels=("queue-solo",)),
            unit(6, ("docs/six.md",), heavy_pending=False),
        ], max_batch=3)
    finally:
        _scope.register_scope_selector(None, is_known_path=None)
    assert members == []
    reasons = {e.number: e.reason for e in excluded}
    assert reasons[1].startswith("stack member")
    assert reasons[2].startswith("decide: hold")
    assert reasons[3].startswith("decide: skip")
    assert reasons[4] == "unknown scope path"
    assert reasons[5].startswith("labelled queue-solo")
    assert reasons[6].startswith("heavy validation already green")


def test_batch_size_is_capped_and_canary_requires_label():
    units = [unit(n, (f"docs/{n}.md",)) for n in range(1, 5)]
    members, excluded = mb.select_batch(units, max_batch=2)
    assert [m.number for m in members] == [1, 2]
    assert [e.number for e in excluded if e.reason.startswith("batch full")] == [3, 4]
    labelled = [unit(7, ("python_prod/b.py",), labels=("queue-canary",)), unit(8, ("python_prod/a.py",))]
    members, _ = mb.select_batch(labelled, max_batch=3, canary=True)
    assert [m.number for m in members] == [7]


def test_candidate_tree_equals_sequential_squash(repo):
    work, origin = repo
    head1 = open_pr(work, 1, {"README.md": "base\nfrom one\n"}, "docs: one")
    head2 = open_pr(work, 2, {"python_prod/a.py": "a = 1\n"}, "feat: two")
    members = [mb.Member(1, head1, "docs: one", ("README.md",), frozenset()),
               mb.Member(2, head2, "feat: two", ("python_prod/a.py",), frozenset())]
    build = mb.build_candidate(str(work), main_sha(origin), members)
    assert [m.number for m in build.included] == [1, 2]
    assert build.conflicts == []
    assert git(work, "show", f"{build.candidate_sha}:README.md") == "base\nfrom one"
    assert git(work, "show", f"{build.candidate_sha}:python_prod/a.py") == "a = 1"
    assert git(work, "log", "--format=%s", "-2", build.candidate_sha).splitlines() == ["feat: two (#2)", "docs: one (#1)"]
    assert build.tree_sha == git(work, "rev-parse", f"{build.candidate_sha}^{{tree}}")


def test_conflict_excludes_only_the_conflicting_pr(repo):
    work, origin = repo
    head1 = open_pr(work, 1, {"README.md": "one\n"})
    head2 = open_pr(work, 2, {"README.md": "two\n"})
    head3 = open_pr(work, 3, {"python_prod/b.py": "b = 3\n"})
    members = [mb.Member(n, h, f"PR {n}", (), frozenset()) for n, h in ((1, head1), (2, head2), (3, head3))]
    build = mb.build_candidate(str(work), main_sha(origin), members)
    assert [m.number for m in build.included] == [1, 3]
    assert [(e.number) for e in build.conflicts] == [2]


def test_head_moved_during_build_is_dropped(repo):
    work, origin = repo
    head1 = open_pr(work, 1, {"README.md": "one\n"})
    stale = mb.Member(1, "0" * 40, "PR 1", (), frozenset())
    build = mb.build_candidate(str(work), main_sha(origin), [stale])
    assert build.included == []
    assert "head moved" in build.conflicts[0].reason
    assert head1 != "0" * 40


@pytest.fixture
def two_prs(repo, monkeypatch):
    work, origin = repo
    head1 = open_pr(work, 1, {"python_prod/a.py": "a = 1\n"}, "feat: one")
    head2 = open_pr(work, 2, {"python_prod/b.py": "b = 2\n"}, "feat: two")
    gh = FakeGh()
    gh.add(1, head1, labels=("queue-canary",), title="feat: one")
    gh.add(2, head2, labels=("queue-canary",), title="feat: two")
    units = [unit(1, ("python_prod/a.py",), labels=("queue-canary",), head=head1), unit(2, ("python_prod/b.py",), labels=("queue-canary",), head=head2)]
    units = [mb.Unit(u.number, u.head_sha, f"feat: {'one' if u.number == 1 else 'two'}", u.labels, u.action, u.files, u.stacked, u.heavy_pending) for u in units]
    monkeypatch.setattr(mb, "seams_of", lambda files: frozenset({f"file:{f}" for f in files}))
    monkeypatch.setattr(mb, "collect_units", lambda *_: units)
    return work, origin, gh, (head1, head2)


def test_all_mode_batches_unlabelled_prs_and_queue_solo_opts_out():
    plain = [unit(7, ("python_prod/b.py",)), unit(8, ("python_prod/a.py",))]
    members, _ = mb.select_batch(plain, max_batch=3, canary=False)
    assert [m.number for m in members] == [7, 8]
    opted_out = [unit(7, ("python_prod/b.py",), labels=("queue-solo",)), unit(8, ("python_prod/a.py",))]
    members, excluded = mb.select_batch(opted_out, max_batch=3, canary=False)
    assert [m.number for m in members] == [8]
    assert any(e.number == 7 and "queue-solo" in e.reason for e in excluded)
    assert mb.resolve_mode("all") == "all"
    assert mb.resolve_mode("everything") == "off"


def run_canary(work, gh, **kwargs):
    return mb.run(mode="canary", repo=REPO, repo_dir=str(work), gh=gh, max_batch=3, now=NOW, **kwargs)


def test_canary_opens_one_candidate_pr_with_a_lint_clean_body_and_labels_members(two_prs):
    work, origin, gh, (head1, head2) = two_prs
    report = run_canary(work, gh)
    assert report["phase"] == "candidate-opened"
    number = report["candidate_pr"]
    candidate = gh.prs[number]
    assert candidate["head"]["ref"].startswith("queue/mb-")
    assert pr_body_lint.lint(candidate["body"], ["python_prod/a.py", "python_prod/b.py"], [], None) == []
    assert f"members=1:{head1},2:{head2}" in candidate["body"]
    assert gh.labels(1) == {"queue-canary", "queue-batched"}
    assert gh.labels(2) == {"queue-canary", "queue-batched"}
    assert gh.dispatched == [["workflow", "run", "code-review.yml", "--repo", REPO, "-f", f"pr_number={number}"]]
    pushed = git(origin, "rev-parse", f"refs/heads/{candidate['head']['ref']}")
    assert pushed == report["candidate"]
    assert main_sha(origin) == report["base"]


def test_a_second_tick_with_an_open_candidate_opens_nothing(two_prs):
    work, origin, gh, _ = two_prs
    first = run_canary(work, gh, evaluate=lambda *_: "pending")
    second = run_canary(work, gh, evaluate=lambda *_: "pending")
    assert second["phase"] == "candidate-open"
    assert len([p for p in gh.prs.values() if p["head"]["ref"].startswith("queue/")]) == 1
    assert first["candidate_pr"] in gh.prs


def test_shadow_and_dry_run_change_nothing_on_github(two_prs):
    work, origin, gh, _ = two_prs
    report = mb.run(mode="shadow", repo=REPO, repo_dir=str(work), gh=gh, max_batch=3, now=NOW, drain=False)
    assert report["phase"] == "shadow"
    assert report["predicted_validation_runs_saved"] == 1
    assert gh.mutations() == []
    assert git(origin, "ls-remote", ".", "refs/heads/queue/*") == ""


def test_main_is_never_written_by_the_queue(two_prs):
    work, origin, gh, _ = two_prs
    before = main_sha(origin)
    run_canary(work, gh)
    assert main_sha(origin) == before


def test_landed_candidate_closes_members_and_clears_labels(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[number]["merged_at"] = iso(NOW)
    gh.prs[number]["state"] = "closed"
    events = mb.reconcile(str(work), REPO, gh, NOW)
    assert sorted((e["member"], e["event"]) for e in events) == [(1, "landed"), (2, "landed")]
    assert all(gh.prs[n]["state"] == "closed" and "queue-batched" not in gh.labels(n) for n in (1, 2))
    assert mb.reconcile(str(work), REPO, gh, NOW) == []


def test_member_pushed_after_the_batch_built_is_not_closed_when_the_candidate_lands(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[1]["head"]["sha"] = "9" * 40
    gh.prs[number]["merged_at"] = iso(NOW)
    gh.prs[number]["state"] = "closed"
    events = mb.reconcile(str(work), REPO, gh, NOW)
    assert (1, "landed-older-head") in [(e["member"], e["event"]) for e in events]
    assert gh.prs[1]["state"] == "open"
    assert "queue-batched" not in gh.labels(1)
    assert gh.prs[2]["state"] == "closed"


def test_member_head_change_abandons_the_candidate_without_blaming_anyone(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    ref = gh.prs[number]["head"]["ref"]
    gh.prs[2]["head"]["sha"] = "8" * 40
    events = mb.reconcile(str(work), REPO, gh, NOW, evaluate=lambda *_: "pending")
    assert events[0]["event"] == "abandoned"
    assert gh.prs[number]["state"] == "closed"
    assert gh.labels(1) == {"queue-canary"} and gh.labels(2) == {"queue-canary"}
    assert git(origin, "ls-remote", ".", f"refs/heads/{ref}") == ""


def test_withdrawn_member_abandons_the_candidate(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[1]["state"] = "closed"
    events = mb.reconcile(str(work), REPO, gh, NOW, evaluate=lambda *_: "pending")
    assert events[0]["event"] == "abandoned"
    assert gh.prs[number]["state"] == "closed"
    assert "queue-batched" not in gh.labels(2)


def test_stuck_candidate_expires(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[number]["created_at"] = iso(NOW - 7 * 3600)
    events = mb.reconcile(str(work), REPO, gh, NOW, evaluate=lambda *_: "pending")
    assert events[0] == {"candidate": number, "event": "abandoned", "reason": "candidate exceeded its time limit"}
    assert gh.prs[number]["state"] == "closed"


def test_red_candidate_is_closed_and_members_validate_alone(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    events = mb.reconcile(str(work), REPO, gh, NOW, evaluate=lambda *_: "red: heavy-validation failure")
    assert events[0]["event"] == "failed"
    assert gh.prs[number]["state"] == "closed"
    for member in (1, 2):
        assert gh.labels(member) == {"queue-canary", "queue-solo"}
        assert any("validates alone" in c for c in gh.comments[member])
    blocked = mb.select_batch(
        [unit(1, ("python_prod/a.py",), labels=tuple(gh.labels(1))), unit(2, ("python_prod/b.py",), labels=tuple(gh.labels(2)))], max_batch=3)
    assert blocked[0] == []


def test_candidate_closed_by_hand_sends_members_to_solo_validation(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[number]["state"] = "closed"
    events = mb.reconcile(str(work), REPO, gh, NOW)
    assert {e["event"] for e in events} == {"failed-closed"}
    assert gh.labels(1) == {"queue-canary", "queue-solo"}


def test_notes_are_posted_once_per_candidate(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[number]["state"] = "closed"
    mb.reconcile(str(work), REPO, gh, NOW)
    gh.prs[1]["labels"].append({"name": "queue-batched"})
    mb.reconcile(str(work), REPO, gh, NOW)
    assert len([c for c in gh.comments[1] if f"closed-{number}" in c]) == 1


def test_off_mode_drains_leftovers_but_opens_nothing(two_prs):
    work, origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    gh.prs[number]["merged_at"] = iso(NOW)
    gh.prs[number]["state"] = "closed"
    report = mb.run(mode="off", repo=REPO, repo_dir=str(work), gh=gh, max_batch=3, now=NOW)
    assert report["phase"] == "off"
    assert {e["event"] for e in report["events"]} == {"landed"}
    assert gh.dispatched == [["workflow", "run", "code-review.yml", "--repo", REPO, "-f", f"pr_number={number}"]]


def test_a_batch_of_one_is_not_opened(two_prs, monkeypatch):
    work, origin, gh, _ = two_prs
    only = [unit(1, ("python_prod/a.py",), labels=("queue-canary",), head=gh.prs[1]["head"]["sha"])]
    monkeypatch.setattr(mb, "collect_units", lambda *_: only)
    report = run_canary(work, gh)
    assert report["phase"] == "too-few"
    assert gh.mutations() == []


def test_candidate_body_lint_failure_opens_nothing(two_prs, monkeypatch):
    work, origin, gh, _ = two_prs
    monkeypatch.setattr(mb.pr_body_lint, "lint", lambda *a, **k: ["Refs: needs an issue"])
    with pytest.raises(RuntimeError, match="fails lint"):
        run_canary(work, gh)
    assert [p for p in gh.prs.values() if p["head"]["ref"].startswith("queue/")] == []
    assert git(origin, "ls-remote", ".", "refs/heads/queue/*") == ""


def _items(heads):
    return [({"number": n, "head": {"sha": h, "ref": f"pr{n}"}, "title": f"PR {n}", "labels": []}, []) for n, h in heads.items()]


def _patch_evaluation(monkeypatch, heads):
    evaluated = []
    monkeypatch.setattr(mb.am, "load_units", lambda gh_, repo_: _items(heads))

    def snapshot(gh_, repo_, item, layers):
        evaluated.append(int(item["number"]))
        return am.Snapshot(pr=am.PrState(number=int(item["number"]), head_sha=item["head"]["sha"], base_ref="main", heavy_state=None))

    monkeypatch.setattr(mb.am, "build_snapshot", snapshot)
    monkeypatch.setattr(mb.am, "decide", lambda snap, defer_heavy=False: am.Action("hold", "stub", snap.pr.number))
    return evaluated


def test_prs_the_state_file_already_holds_are_not_snapshotted_again(monkeypatch):
    heads = {1: "a" * 40, 2: "b" * 40, 3: "c" * 40, 4: "d" * 40}
    evaluated = _patch_evaluation(monkeypatch, heads)
    hints = {
        1: ("a" * 40, "hold", "tier-0 running: Ruff"),
        2: ("b" * 40, "hold", "heavy-validation not success"),
        3: ("0" * 40, "hold", "tier-0 running: Ruff"),
        4: ("d" * 40, "hold", "error: boom"),
    }
    units = mb.collect_units(FakeGh(), REPO, hints)
    assert sorted(evaluated) == [2, 3, 4]
    assert {u.number: u.action.reason for u in units}[1] == "tier-0 running: Ruff"


def test_without_hints_every_pr_is_evaluated(monkeypatch):
    evaluated = _patch_evaluation(monkeypatch, {1: "a" * 40, 2: "b" * 40})
    mb.collect_units(FakeGh(), REPO)
    assert sorted(evaluated) == [1, 2]


def test_a_merge_hint_is_never_trusted_without_a_fresh_snapshot(monkeypatch):
    evaluated = _patch_evaluation(monkeypatch, {1: "a" * 40})
    mb.collect_units(FakeGh(), REPO, {1: ("a" * 40, "merge", "all gates green")})
    assert evaluated == [1]


def test_a_merge_ready_unit_collects_changed_files(monkeypatch):
    monkeypatch.setattr(mb.am, "load_units", lambda gh_, repo_: _items({1: "a" * 40}))
    monkeypatch.setattr(mb.am, "build_snapshot", lambda *_: am.Snapshot(pr=am.PrState(number=1, head_sha="a" * 40, base_ref="main", heavy_state="success")))
    monkeypatch.setattr(mb.am, "decide", lambda snap, defer_heavy=False: am.Action("merge", "all gates green", 1))

    def gh(args):
        assert args[:2] == ["api", "--paginate"] and args[2].startswith("repos/o/r/pulls/1/files"), args
        return json.dumps([{"filename": "python_prod/a.py"}, {"filename": "docs/a.md"}])

    units = mb.collect_units(gh, REPO)
    assert units[0].files == ("python_prod/a.py", "docs/a.md")


def test_load_hints_reads_the_auto_merge_state_and_ignores_a_broken_file(tmp_path):
    good = tmp_path / "s.json"
    good.write_text(json.dumps({"prs": [{"number": 5, "head": "h", "action": "hold", "reason": "r"}]}))
    assert mb.load_hints(str(good)) == {5: ("h", "hold", "r")}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert mb.load_hints(str(bad)) == {}
    assert mb.load_hints(None) == {} and mb.load_hints(str(tmp_path / "missing.json")) == {}


def test_a_github_error_is_reported_as_one_json_line_and_exits_zero(monkeypatch, capsys):
    def boom(**_):
        raise am.GhError("HTTP 403: API rate limit exceeded")

    monkeypatch.setattr(mb, "run", boom)
    assert mb.main(["--repo", REPO, "--json-line"]) == 0
    line = json.loads(capsys.readouterr().out)
    assert line["merge_batch"]["phase"] == "error" and "rate limit" in line["merge_batch"]["error"]


@pytest.mark.parametrize(
    ("age_seconds", "event", "expected_state"),
    [(6 * 3600 - 1, "open", "open"), (6 * 3600, "abandoned", "closed")],
)
def test_a_candidate_is_abandoned_once_it_reaches_its_time_limit(two_prs, age_seconds, event, expected_state):
    work, _origin, gh, _ = two_prs
    number = run_canary(work, gh)["candidate_pr"]
    created = int(NOW)
    gh.prs[number]["created_at"] = iso(created)
    events = mb.reconcile(str(work), REPO, gh, created + age_seconds, evaluate=lambda *_: "pending")
    assert [e["event"] for e in events] == [event]
    assert gh.prs[number]["state"] == expected_state


@pytest.mark.parametrize(("age_seconds", "removed"), [(6 * 3600 - 1, []), (6 * 3600, ["queue/mb-old"])])
def test_a_leftover_queue_branch_is_removed_from_six_hours(repo, age_seconds, removed):
    work, origin = repo
    git(work, "push", "-q", "origin", "HEAD:refs/heads/queue/mb-old")
    created = int(NOW)

    def gh(args):
        return json.dumps({"commit": {"committer": {"date": iso(created)}}}) if "commits" in args[-1] else "[]"

    assert mb.gc_queue_refs(str(work), REPO, gh, created + age_seconds) == removed
    assert (git(origin, "ls-remote", ".", "refs/heads/queue/*") == "") is bool(removed)


@pytest.mark.parametrize(
    ("reason", "heavy", "verdict"),
    [
        ("all gates green", "success", "pending"),
        ("heavy-validation not success", "pending", "pending"),
        ("heavy-validation not success", "failure", "red: heavy-validation failure"),
        ("heavy-validation not success", "error", "red: heavy-validation error"),
        ("tier-0 red: Lint", "pending", "red: tier-0 red: Lint"),
        ("tier-0 running: Lint", "pending", "pending"),
    ],
)
def test_a_candidate_is_red_only_for_a_red_gate(monkeypatch, reason, heavy, verdict):
    snap = am.Snapshot(pr=am.PrState(number=9, head_sha="c" * 40, base_ref="main", heavy_state=heavy))
    monkeypatch.setattr(mb.am, "build_snapshot", lambda *_: snap)
    monkeypatch.setattr(mb.am, "decide", lambda _snap: am.Action("hold", reason, 9))
    assert mb.candidate_verdict(FakeGh(), REPO, {"number": 9}) == verdict


def test_a_queue_branch_is_not_collected_as_a_member(monkeypatch):
    evaluated = _patch_evaluation(monkeypatch, {1: "a" * 40})
    queue = [({"number": 9, "head": {"sha": "c" * 40, "ref": "queue/mb-x"}, "title": "q", "labels": []}, [])]
    monkeypatch.setattr(mb.am, "load_units", lambda *_: [*queue, *_items({1: "a" * 40})])
    assert [u.number for u in mb.collect_units(FakeGh(), REPO)] == evaluated == [1]


def test_a_hinted_unit_keeps_its_hold_and_counts_as_heavy_pending(monkeypatch):
    _patch_evaluation(monkeypatch, {1: "a" * 40})
    units = mb.collect_units(FakeGh(), REPO, {1: ("a" * 40, "hold", "tier-0 running: Ruff")})
    assert units == [mb.Unit(1, "a" * 40, "PR 1", (), am.Action("hold", "tier-0 running: Ruff", 1), (), False, True)]


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        (["--mode", "canary"], {}, {"mode": "canary", "drain": True, "max_batch": mb.resolve_max_batch(None)}),
        (["--mode", "canary", "--dry-run"], {}, {"mode": "shadow", "drain": False, "max_batch": mb.resolve_max_batch(None)}),
        (["--mode", "off", "--dry-run"], {}, {"mode": "off", "drain": False, "max_batch": mb.resolve_max_batch(None)}),
        (["--mode", "canary"], {"MERGE_BATCH_MAX": "2"}, {"mode": "canary", "drain": True, "max_batch": 2}),
        (["--mode", "canary", "--max-batch", "3"], {"MERGE_BATCH_MAX": "2"}, {"mode": "canary", "drain": True, "max_batch": 3}),
    ],
    ids=["live", "dry run is shadow without draining", "dry run of off stays off", "max from the environment", "flag wins"],
)
def test_the_command_line_decides_mode_drain_and_batch_size(monkeypatch, capsys, argv, env, expected):
    monkeypatch.delenv("MERGE_BATCH_MAX", raising=False)
    monkeypatch.delenv("MERGE_BATCH_MODE", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen = {}
    monkeypatch.setattr(mb, "run", lambda **kwargs: seen.update(kwargs) or {})
    assert mb.main(["--repo", REPO, *argv]) == 0
    assert {name: seen[name] for name in expected} == expected


def test_a_missing_repository_exits_two(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert mb.main([]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "--repo or GITHUB_REPOSITORY required"}


def test_reconcile_closes_member_before_unlabeling_on_merged_candidate() -> None:
    ops: list[str] = []
    candidate = {
        "number": 90,
        "state": "closed",
        "merged_at": "2026-12-03T00:00:00Z",
        "created_at": "2026-12-03T00:00:00Z",
        "head": {"ref": "queue/b1", "sha": "c" * 40},
        "body": mb.candidate_body("0" * 40, [mb.Unit(11, "a" * 40, "feat", [], False, [])]),
    }
    member = {
        "number": 11,
        "state": "open",
        "head": {"sha": "a" * 40},
        "labels": [{"name": am.BATCHED_LABEL}],
    }

    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        if f"repos/{REPO}/pulls?state=all" in joined:
            return json.dumps([candidate])
        if f"repos/{REPO}/pulls/11" in joined and "PATCH" not in args:
            return json.dumps(member)
        if f"repos/{REPO}/issues/11/comments" in joined and "POST" not in args:
            return "[]"
        if f"repos/{REPO}/issues/11/comments" in joined and "POST" in args:
            ops.append("note")
            return "{}"
        if f"repos/{REPO}/pulls/11" in joined and "PATCH" in args:
            ops.append("close-member")
            return "{}"
        if f"repos/{REPO}/issues/11/labels/{am.BATCHED_LABEL}" in joined and "DELETE" in args:
            ops.append("unlabel-member")
            return "{}"
        return "{}"

    events = mb.reconcile(".", REPO, gh, 0.0)
    assert events == [{"candidate": 90, "member": 11, "event": "landed"}]
    assert ops.index("close-member") < ops.index("unlabel-member")


def test_reconcile_closes_red_candidate_before_unlabeling_members(monkeypatch) -> None:
    ops: list[str] = []
    candidate = {
        "number": 91,
        "state": "open",
        "merged_at": None,
        "created_at": "2026-12-03T00:00:00Z",
        "head": {"ref": "queue/b2", "sha": "d" * 40},
        "body": mb.candidate_body("0" * 40, [mb.Unit(12, "b" * 40, "feat", [], False, [])]),
    }
    member = {
        "number": 12,
        "state": "open",
        "head": {"sha": "b" * 40},
        "labels": [{"name": am.BATCHED_LABEL}],
    }
    monkeypatch.setattr(mb, "_drop_branch", lambda *_a: ops.append("drop-branch"))

    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        if f"repos/{REPO}/pulls?state=all" in joined:
            return json.dumps([candidate])
        if f"repos/{REPO}/pulls/12" in joined and "PATCH" not in args:
            return json.dumps(member)
        if "comments" in joined and "POST" not in args:
            return "[]"
        if f"repos/{REPO}/issues/91/comments" in joined and "POST" in args:
            ops.append("note-candidate")
            return "{}"
        if f"repos/{REPO}/pulls/91" in joined and "PATCH" in args:
            ops.append("close-candidate")
            return "{}"
        if f"repos/{REPO}/issues/12/labels/{am.BATCHED_LABEL}" in joined and "DELETE" in args:
            ops.append("unlabel-member")
            return "{}"
        if f"repos/{REPO}/issues/12/labels" in joined and "POST" in args:
            ops.append("label-solo")
            return "{}"
        return "{}"

    events = mb.reconcile(".", REPO, gh, 0.0, evaluate=lambda *_a: "red: test failed")
    assert events == [{"candidate": 91, "event": "failed", "reason": "red: test failed"}]
    assert ops.index("close-candidate") < ops.index("unlabel-member")
