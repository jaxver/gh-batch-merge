"""Minimal configurable validation-scope hook for gh-batch-merge."""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Sequence
from typing import Any

from gh_batch_merge.config import Config, load_config

ScopeSelector = Callable[[list[str], bool], dict[str, Any]]
_CUSTOM_SELECTOR: ScopeSelector | None = None
_CUSTOM_PATH_CHECK: Callable[[str], bool] | None = None


class ScopeError(RuntimeError):
    """Changed-path evidence could not be read or mapped safely."""


def register_scope_selector(
    selector: ScopeSelector | None,
    *,
    is_known_path: Callable[[str], bool] | None = None,
) -> None:
    """Register (or clear) an optional user-supplied validation scope selector."""
    global _CUSTOM_SELECTOR, _CUSTOM_PATH_CHECK
    _CUSTOM_SELECTOR = selector
    _CUSTOM_PATH_CHECK = is_known_path


def _is_known_scope_path(path: str, *, config: Config | None = None) -> bool:
    cleaned = path.strip()
    if not cleaned:
        return False
    if _CUSTOM_PATH_CHECK is not None:
        return bool(_CUSTOM_PATH_CHECK(cleaned))
    cfg = config or load_config()
    if not cfg.known_scope_patterns:
        return True
    normalized = cleaned.replace("\\", "/").lstrip("./")
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in cfg.known_scope_patterns)


def select_scope(
    files: Sequence[str],
    *,
    pull_request: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return a schema-v1 scope plan for changed PR files."""
    normalized = [str(f).strip().replace("\\", "/").lstrip("./") for f in files if str(f).strip()]
    if _CUSTOM_SELECTOR is not None:
        return _CUSTOM_SELECTOR(normalized, pull_request)
    cfg = config or load_config()
    selected_gates: list[str] = []
    for path in normalized:
        if path.startswith(".github/workflows/"):
            selected_gates.append("workflow_contract")
    selected_gates = sorted(set(selected_gates))
    return {
        "schema_version": 1,
        "required_children": [],
        "selected_gates": selected_gates,
        "candidate_suites": [],
        "jobs": {
            "python_test_suite": {
                "selected": any(p.endswith(".py") for p in normalized),
                "reason": "python files changed" if any(p.endswith(".py") for p in normalized) else "no python files",
            }
        },
        "flags": {
            "specification": any(p.startswith("docs/") or p.endswith(".md") for p in normalized),
        },
        "expected_always": [
            {"workflow": wf, "name": name} for wf, name in cfg.expected_always
        ],
    }
