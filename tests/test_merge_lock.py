from __future__ import annotations

from pathlib import Path

from gh_batch_merge import auto_merge as am
from gh_batch_merge import merge_lock


def test_a_second_run_cannot_act_while_another_is_acting(tmp_path: Path):
    path = tmp_path / "lock"
    with merge_lock.ActionLock(path).acting(landing=False, read_at=0) as first:
        with merge_lock.ActionLock(path).acting(landing=False, read_at=0) as second:
            assert (first, second) == ("", "another merge run is acting")
    with merge_lock.ActionLock(path).acting(landing=False, read_at=0) as third:
        assert third == ""


def test_a_landing_is_refused_when_another_run_landed_after_the_read(tmp_path: Path):
    path = tmp_path / "lock"
    now = [100.0]
    lock = merge_lock.ActionLock(path, clock=lambda: now[0])
    lock.landed()
    with lock.acting(landing=True, read_at=90) as stale:
        assert "landed after" in stale
    with lock.acting(landing=False, read_at=90) as other:
        assert other == ""
    with lock.acting(landing=True, read_at=101) as fresh:
        assert fresh == ""


def test_without_a_lock_file_nothing_is_serialised(monkeypatch):
    monkeypatch.delenv(merge_lock.LOCK_ENV, raising=False)
    lock = merge_lock.from_env()
    with lock.acting(landing=True, read_at=0) as verdict:
        assert verdict == ""
    lock.landed()


def test_auto_merge_defers_its_action_while_another_run_acts(tmp_path: Path, monkeypatch):
    path = tmp_path / "lock"
    monkeypatch.setenv(merge_lock.LOCK_ENV, str(path))
    executed = []
    monkeypatch.setattr(am, "execute", lambda *a: executed.append(a) or "merged")
    with merge_lock.ActionLock(path).acting(landing=False, read_at=0):
        assert am.act(am.Action("merge", "green", 7), None, None, None, "o/r", ".", read_at=0) == "deferred: another merge run is acting"
    assert executed == []
    assert am.act(am.Action("merge", "green", 7), None, None, None, "o/r", ".", read_at=10**12) == "merged"
    assert am.act(am.Action("merge", "green", 7), None, None, None, "o/r", ".", read_at=0).startswith("deferred: another merge run landed")
    assert len(executed) == 1
