"""Configuration loader for gh-batch-merge (stdlib tomllib + env overrides)."""

from __future__ import annotations

import os
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

DEFAULT_CONFIG_FILES = ("gh-batch-merge.toml", "pyproject.toml")
DEFAULT_TIER1_JOB_NAMES: tuple[str, ...] = (
    "Focused heavy validation",
    "heavy-validation",
    "integration-tests",
)
DEFAULT_HEAVY_AGGREGATE_JOB_NAMES: tuple[str, ...] = (
    "Focused aggregate",
    "Heavy dispatch aggregate",
)
DEFAULT_ADMISSION_JOB_NAMES: tuple[str, ...] = (
    "heavy-admission",
    "Heavy validation nudge",
    "Admit settled heads to heavy validation",
)
DEFAULT_DISPATCH_ONLY_JOB_NAMES: tuple[str, ...] = (
    "dedicated",
    "Scheduled checks",
    "Full validation",
)
DEFAULT_AGENTIC_JOB_NAMES: tuple[str, ...] = (
    "preflight",
    "update_state",
    "repair",
    "review",
    "code-review",
)


@dataclass(frozen=True)
class Config:
    """Repository-level policy settings for gh-batch-merge."""

    focused_check: str = "Focused PR validation"
    focused_workflow: str = "validation-gates.yml"
    heavy_context: str = "heavy-validation"
    heavy_workflows: dict[str, str] = field(
        default_factory=lambda: {"validation-gates.yml": "Validation Gates"}
    )
    aggregate_job_names: dict[str, str] = field(
        default_factory=lambda: {"validation-gates.yml": "Focused aggregate"}
    )
    core_main_workflows: tuple[str, ...] = (
        "Validation Gates",
        "Test Suite",
        "Lint",
    )
    advisory_checks: tuple[str, ...] = (
        "Advisory cost report",
        "CI report",
        "Summary report",
    )
    sensitive_exact_paths: tuple[str, ...] = (
        ".github/workflows/",
        ".github/actions/",
        "ruff.toml",
        ".pre-commit-config.yaml",
    )
    sensitive_path_patterns: tuple[str, ...] = ()
    default_bot_login: str = "github-actions[bot]"
    bot_logins: tuple[str, ...] = ("github-actions[bot]",)
    ocr_workflow: str = "code-review.yml"
    ocr_workflow_name: str = "Code Review"
    repair_workflow: str = "pr-review-loop.yml"
    repair_workflow_name: str = "PR Review Loop"
    acks_path: str = ".gh-batch-merge/integrity-acks.json"
    batch_push_marker: str = "GH_BATCH_MERGE_PUSH"
    known_scope_patterns: tuple[str, ...] = ()
    tier1_job_names: tuple[str, ...] = DEFAULT_TIER1_JOB_NAMES
    heavy_aggregate_job_names: tuple[str, ...] = DEFAULT_HEAVY_AGGREGATE_JOB_NAMES
    admission_job_names: tuple[str, ...] = DEFAULT_ADMISSION_JOB_NAMES
    dispatch_only_job_names: tuple[str, ...] = DEFAULT_DISPATCH_ONLY_JOB_NAMES
    agentic_job_names: tuple[str, ...] = DEFAULT_AGENTIC_JOB_NAMES
    matrix_reuse_proof: str = "Matrix reuse verified"
    scope_seams_proof: str = "Detect changed validation scopes"
    expected_always: tuple[tuple[str, str], ...] = (
        ("validation-gates.yml", "Focused PR validation"),
    )
    worktree_setup_cmd: tuple[str, ...] = ()
    formal_accept_cmd: tuple[str, ...] = ()
    trivial_seams: tuple[str, ...] = ()
    report_marker: str = "pr-report"


def _str_tuple(value: Any, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return fallback
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return fallback


def _cmd_tuple(value: Any, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return fallback
    if isinstance(value, str):
        return tuple(shlex.split(value))
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if str(item))
    return fallback


def _str_dict(value: Any, fallback: dict[str, str]) -> dict[str, str]:
    if isinstance(value, str):
        parsed: dict[str, str] = {}
        for item in value.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                if k.strip() and v.strip():
                    parsed[k.strip()] = v.strip()
        return parsed or dict(fallback)
    if not isinstance(value, Mapping):
        return dict(fallback)
    return {str(k): str(v) for k, v in value.items()}


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    raw = env.get(f"GH_BATCH_MERGE_{name}")
    return raw.strip() if raw is not None and raw.strip() else None


def _read_toml_table(start_dir: Path | None) -> dict[str, Any]:
    root = Path(start_dir) if start_dir is not None else Path.cwd()
    for name in DEFAULT_CONFIG_FILES:
        candidate = root / name
        if not candidate.is_file():
            continue
        data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        if name == "pyproject.toml":
            table = (data.get("tool") or {}).get("gh-batch-merge")
            if isinstance(table, Mapping):
                return dict(table)
            continue
        section = data.get("gh_batch_merge")
        if isinstance(section, Mapping):
            return dict(section)
        return dict(data)
    return {}


def _expected_always(value: Any, fallback: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    if isinstance(value, str):
        pairs: list[tuple[str, str]] = []
        for item in value.split(","):
            if ":" in item:
                wf, name = item.split(":", 1)
                if wf.strip() and name.strip():
                    pairs.append((wf.strip(), name.strip()))
        return tuple(pairs) if pairs else fallback
    if not isinstance(value, (list, tuple)):
        return fallback
    pairs = []
    for entry in value:
        if isinstance(entry, Mapping) and entry.get("workflow") and entry.get("name"):
            pairs.append((str(entry["workflow"]), str(entry["name"])))
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            pairs.append((str(entry[0]), str(entry[1])))
    return tuple(pairs) if pairs else fallback


def load_config(
    repo_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Config:
    """Load Config from gh-batch-merge.toml, pyproject.toml, and GH_BATCH_MERGE_* env vars."""
    environ = os.environ if env is None else env
    raw = _read_toml_table(repo_root)
    base = Config()

    def s(key: str, env_key: str, default: str) -> str:
        if (val := _env_value(environ, env_key)) is not None:
            return val
        return str(raw[key]) if key in raw and raw[key] is not None else default

    def t(key: str, env_key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        if (val := _env_value(environ, env_key)) is not None:
            return _str_tuple(val, default)
        return _str_tuple(raw.get(key), default)

    def c(key: str, env_key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        if (val := _env_value(environ, env_key)) is not None:
            return _cmd_tuple(val, default)
        return _cmd_tuple(raw.get(key), default)

    def d(key: str, env_key: str, default: dict[str, str]) -> dict[str, str]:
        if (val := _env_value(environ, env_key)) is not None:
            return _str_dict(val, default)
        return _str_dict(raw.get(key), default)

    default_bot = s("default_bot_login", "DEFAULT_BOT_LOGIN", base.default_bot_login)
    configured_bots = t("bot_logins", "BOT_LOGINS", (default_bot,))
    bot_logins = tuple(dict.fromkeys((default_bot, *configured_bots)))
    expected_env = _env_value(environ, "EXPECTED_ALWAYS")

    return Config(
        focused_check=s("focused_check", "FOCUSED_CHECK", base.focused_check),
        focused_workflow=s("focused_workflow", "FOCUSED_WORKFLOW", base.focused_workflow),
        heavy_context=s("heavy_context", "HEAVY_CONTEXT", base.heavy_context),
        heavy_workflows=d("heavy_workflows", "HEAVY_WORKFLOWS", base.heavy_workflows),
        aggregate_job_names=d("aggregate_job_names", "AGGREGATE_JOB_NAMES", base.aggregate_job_names),
        core_main_workflows=t("core_main_workflows", "CORE_MAIN_WORKFLOWS", base.core_main_workflows),
        advisory_checks=t("advisory_checks", "ADVISORY_CHECKS", base.advisory_checks),
        sensitive_exact_paths=t("sensitive_exact_paths", "SENSITIVE_EXACT_PATHS", base.sensitive_exact_paths),
        sensitive_path_patterns=t("sensitive_path_patterns", "SENSITIVE_PATH_PATTERNS", base.sensitive_path_patterns),
        default_bot_login=default_bot,
        bot_logins=bot_logins,
        ocr_workflow=s("ocr_workflow", "OCR_WORKFLOW", base.ocr_workflow),
        ocr_workflow_name=s("ocr_workflow_name", "OCR_WORKFLOW_NAME", base.ocr_workflow_name),
        repair_workflow=s("repair_workflow", "REPAIR_WORKFLOW", base.repair_workflow),
        repair_workflow_name=s("repair_workflow_name", "REPAIR_WORKFLOW_NAME", base.repair_workflow_name),
        acks_path=s("acks_path", "ACKS_PATH", base.acks_path),
        batch_push_marker=s("batch_push_marker", "BATCH_PUSH_MARKER", base.batch_push_marker),
        known_scope_patterns=t("known_scope_patterns", "KNOWN_SCOPE_PATTERNS", base.known_scope_patterns),
        tier1_job_names=t("tier1_job_names", "TIER1_JOB_NAMES", base.tier1_job_names),
        heavy_aggregate_job_names=t(
            "heavy_aggregate_job_names", "HEAVY_AGGREGATE_JOB_NAMES", base.heavy_aggregate_job_names
        ),
        admission_job_names=t("admission_job_names", "ADMISSION_JOB_NAMES", base.admission_job_names),
        dispatch_only_job_names=t(
            "dispatch_only_job_names", "DISPATCH_ONLY_JOB_NAMES", base.dispatch_only_job_names
        ),
        agentic_job_names=t("agentic_job_names", "AGENTIC_JOB_NAMES", base.agentic_job_names),
        matrix_reuse_proof=s("matrix_reuse_proof", "MATRIX_REUSE_PROOF", base.matrix_reuse_proof),
        scope_seams_proof=s("scope_seams_proof", "SCOPE_SEAMS_PROOF", base.scope_seams_proof),
        expected_always=_expected_always(
            expected_env if expected_env is not None else raw.get("expected_always"),
            base.expected_always,
        ),
        worktree_setup_cmd=c("worktree_setup_cmd", "WORKTREE_SETUP_CMD", base.worktree_setup_cmd),
        formal_accept_cmd=c("formal_accept_cmd", "FORMAL_ACCEPT_CMD", base.formal_accept_cmd),
        trivial_seams=t("trivial_seams", "TRIVIAL_SEAMS", base.trivial_seams),
        report_marker=s("report_marker", "REPORT_MARKER", base.report_marker),
    )
