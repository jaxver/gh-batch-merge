"""Serialises the actions of merge runs that can overlap: the timed pass and a webhook reaction. A run refuses to
act while another acts, and refuses to land a pull request it read before another run landed one."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_ENV = "AUTOMERGE_LOCK_FILE"


class ActionLock:
    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock

    @contextmanager
    def acting(self, *, landing: bool, read_at: float) -> Iterator[str]:
        if self._path is None:
            yield ""
            return
        import fcntl

        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield "another merge run is acting"
                return
            if landing and self._last_landing() >= read_at:
                yield "another merge run landed after this pull request was read"
                return
            yield ""

    def landed(self) -> None:
        if self._path is not None:
            self._stamp().write_text(f"{self._clock()}\n", encoding="utf-8")

    def _stamp(self) -> Path:
        return self._path.with_name(f"{self._path.name}.landed")

    def _last_landing(self) -> float:
        try:
            return float(self._stamp().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return float("-inf")


def from_env() -> ActionLock:
    path = os.environ.get(LOCK_ENV, "").strip()
    return ActionLock(Path(path) if path else None)
