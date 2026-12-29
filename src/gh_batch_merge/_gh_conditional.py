"""Minimal conditional-read hook (no-op passthrough to gh CLI by default)."""

from __future__ import annotations

from collections.abc import Sequence


class ReadError(OSError, RuntimeError):
    """Raised when a conditional read hook fails."""


def read(args: Sequence[str]) -> str | None:
    """Return cached response body if available, otherwise None to invoke gh CLI."""
    del args
    return None
