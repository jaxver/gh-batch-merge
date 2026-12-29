"""Generalized tier-0 check classification, conclusion taxonomy, and verdict resolver."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from gh_batch_merge.config import (
    DEFAULT_ADMISSION_JOB_NAMES,
    DEFAULT_AGENTIC_JOB_NAMES,
    DEFAULT_DISPATCH_ONLY_JOB_NAMES,
    DEFAULT_HEAVY_AGGREGATE_JOB_NAMES,
    DEFAULT_TIER1_JOB_NAMES,
    Config,
    load_config,
)

TIER1_JOB_NAMES = frozenset(DEFAULT_TIER1_JOB_NAMES)
HEAVY_AGGREGATE_JOB_NAMES = frozenset(DEFAULT_HEAVY_AGGREGATE_JOB_NAMES)
ADMISSION_JOB_NAMES = frozenset(DEFAULT_ADMISSION_JOB_NAMES)
DISPATCH_ONLY_JOB_NAMES = frozenset(DEFAULT_DISPATCH_ONLY_JOB_NAMES)
AGENTIC_JOB_NAMES = frozenset(DEFAULT_AGENTIC_JOB_NAMES)

CONCLUSION_CLASSES: dict[str, str] = {
    "success": "ok",
    "skipped": "ok",
    "neutral": "ok",
    "failure": "actionable",
    "timed_out": "timeout",
    "cancelled": "indeterminate",
    "stale": "indeterminate",
    "startup_failure": "indeterminate",
    "action_required": "blocked",
}
_DEFAULT_CFG = load_config()
UNSEEN_CONCLUSION_CLASS = "indeterminate"
FOCUSED_WORKFLOW = _DEFAULT_CFG.focused_workflow
FOCUSED_AGGREGATE = _DEFAULT_CFG.focused_check
MATRIX_REUSE_PROOF = _DEFAULT_CFG.matrix_reuse_proof
SCOPE_SEAMS_PROOF = _DEFAULT_CFG.scope_seams_proof
MATRIX_REUSED_CHECKS: frozenset[str] = frozenset({FOCUSED_AGGREGATE})

Identity = tuple[str, str]


def is_tier0(name: str, *, config: Config | None = None) -> bool:
    """Return True if a check-run name belongs to fast tier-0 validation."""
    cfg = config or load_config()
    text = str(name or "")
    excluded = (
        frozenset(cfg.tier1_job_names)
        | frozenset(cfg.heavy_aggregate_job_names)
        | frozenset(cfg.admission_job_names)
        | frozenset(cfg.dispatch_only_job_names)
    )
    if text in excluded:
        return False
    prefix = text.split(" / ", 1)[0].strip()
    return prefix not in frozenset(cfg.dispatch_only_job_names) and prefix not in frozenset(
        cfg.agentic_job_names
    )


def conclusion_class(conclusion: str) -> str:
    return CONCLUSION_CLASSES.get(str(conclusion or ""), UNSEEN_CONCLUSION_CLASS)


@dataclass(frozen=True)
class Tier0Verdict:
    evaluated_sha: str
    state: str
    expected: tuple[str, ...]
    missing: tuple[str, ...]
    red: tuple[dict[str, str], ...]
    blocked: tuple[dict[str, str], ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "evaluated_sha": self.evaluated_sha,
            "state": self.state,
            "expected": list(self.expected),
            "missing": list(self.missing),
            "red": [dict(r) for r in self.red],
            "blocked": [dict(b) for b in self.blocked],
        }


def _ref(run: Mapping[str, object]) -> dict[str, str]:
    return {
        "name": str(run.get("name", "")),
        "conclusion": str(run.get("conclusion", "")),
        "url": str(run.get("html_url") or run.get("details_url") or ""),
    }


def _identity(item: object) -> Identity:
    if isinstance(item, Mapping):
        workflow, name = str(item.get("workflow") or ""), str(item.get("name") or "")
    elif isinstance(item, (tuple, list)) and len(item) == 2:
        workflow, name = str(item[0] or ""), str(item[1] or "")
    else:
        raise ValueError(f"expected entry must name its owning workflow, got {item!r}")
    if not workflow or not name:
        raise ValueError(f"expected entry has no workflow or name: {item!r}")
    return workflow, name


def _workflow_file(path: object) -> str:
    return str(path or "").split("@", 1)[0].rsplit("/", 1)[-1]


def enrich_check_runs(
    check_runs: Iterable[Mapping[str, object]],
    workflow_runs: Iterable[Mapping[str, object]],
) -> list[dict[str, object]]:
    by_suite: dict[int, Mapping[str, object] | None] = {}
    for run in workflow_runs:
        if suite := run.get("check_suite_id"):
            key = int(suite)
            by_suite[key] = None if key in by_suite else run
    out: list[dict[str, object]] = []
    for check in check_runs:
        enriched = dict(check)
        if "workflow" in check:
            out.append(enriched)
            continue
        suite_obj = check.get("check_suite")
        suite = (suite_obj.get("id") if isinstance(suite_obj, Mapping) else None) or check.get(
            "check_suite_id"
        )
        run = by_suite.get(int(suite)) if suite else None
        if run is None or check.get("head_sha") != run.get("head_sha"):
            enriched.update(workflow="", event="", head_sha="", run_id=0, run_attempt=0, pull_requests=[])
        else:
            prs = run.get("pull_requests")
            enriched.update(
                workflow=_workflow_file(run.get("path")),
                event=str(run.get("event") or ""),
                head_sha=str(run.get("head_sha") or ""),
                run_id=int(run.get("id") or 0),
                run_attempt=int(run.get("run_attempt") or 0),
                pull_requests=[
                    int(pr["number"])
                    for pr in (prs if isinstance(prs, list) else [])
                    if isinstance(pr, Mapping) and pr.get("number") is not None
                ],
            )
        out.append(enriched)
    return out


def _proven(
    run: Mapping[str, object],
    sha: str,
    pr_number: int | None,
    event: str = "pull_request",
) -> bool:
    if (
        not run.get("workflow")
        or run.get("event") != event
        or str(run.get("head_sha") or "") != sha
        or int(run.get("run_id") or 0) <= 0
        or int(run.get("run_attempt") or 0) <= 0
    ):
        return False
    return pr_number is None or pr_number in (run.get("pull_requests") or [])


def resolve_verdict(
    *,
    evaluated_sha: str,
    expected: Iterable[Mapping[str, str] | tuple[str, str]],
    check_runs: Iterable[Mapping[str, object]],
    workflow_runs: Iterable[Mapping[str, object]] = (),
    pr_number: int | None = None,
    event: str = "pull_request",
    config: Config | None = None,
) -> Tier0Verdict:
    cfg = config or load_config()
    sha, identities = str(evaluated_sha), tuple(dict.fromkeys(_identity(i) for i in expected))
    required = set(identities)
    newest: dict[Identity, tuple[tuple[int, int, int], Mapping[str, object]]] = {}
    for run in enrich_check_runs(check_runs, workflow_runs):
        if not is_tier0(str(run.get("name", "")), config=cfg) or not _proven(
            run, sha, pr_number, event
        ):
            continue
        key = (str(run["workflow"]), str(run.get("name", "")))
        order = (
            int(run.get("run_id") or 0),
            int(run.get("run_attempt") or 0),
            int(run.get("id") or 0),
        )
        if (cur := newest.get(key)) is None or order >= cur[0]:
            newest[key] = (order, run)
    latest = {k: r for k, (_, r) in newest.items()}

    def run_key(r: Mapping[str, object]) -> tuple[int, int]:
        return int(r.get("run_id") or 0), int(r.get("run_attempt") or 0)

    focused_wf = cfg.focused_workflow
    current_focused = max(
        (run_key(r) for (wf, _), r in latest.items() if wf == focused_wf),
        default=(0, 0),
    )

    def verified_same_attempt(name: str, candidate: Mapping[str, object] | None) -> bool:
        proof = latest.get((focused_wf, name))
        return (
            bool(proof)
            and proof.get("status") == "completed"
            and proof.get("conclusion") == "success"
            and (k := run_key(proof)) != (0, 0)
            and k == current_focused
            and (candidate is None or run_key(candidate) == k)
        )

    def covered_by_reuse(key: Identity, candidate: Mapping[str, object] | None) -> bool:
        wf, name = key
        if wf != focused_wf or (candidate is not None and candidate.get("conclusion") != "skipped"):
            return False
        reusable = frozenset({cfg.focused_check}) | MATRIX_REUSED_CHECKS
        return name in reusable and (
            verified_same_attempt(cfg.matrix_reuse_proof, candidate)
            or (candidate is not None and verified_same_attempt(cfg.scope_seams_proof, candidate))
        )

    missing = tuple(
        n for wf, n in identities if (wf, n) not in latest and not covered_by_reuse((wf, n), None)
    )
    red: list[dict[str, str]] = []
    blocked: list[dict[str, str]] = []
    indeterminate = not identities or bool(missing)
    for key, run in latest.items():
        if key not in required:
            continue
        cls = conclusion_class(str(run.get("conclusion", "")))
        if str(run.get("status", "completed")) != "completed":
            indeterminate = True
        elif cls in ("actionable", "timeout"):
            red.append(_ref(run))
        elif cls == "blocked":
            blocked.append(_ref(run))
        elif str(run.get("conclusion", "")) != "success" and not covered_by_reuse(key, run):
            indeterminate = True
    state = "blocked" if blocked else ("indeterminate" if indeterminate else ("red" if red else "green"))
    return Tier0Verdict(
        evaluated_sha=sha,
        state=state,
        expected=tuple(n for _, n in identities),
        missing=missing,
        red=tuple(red),
        blocked=tuple(blocked),
    )


def expected_identities(plan: Mapping[str, object], *, config: Config | None = None) -> tuple[dict[str, str], ...]:
    """Derive expected check identities ({workflow, name}) from a scope plan."""
    if plan.get("schema_version") != 1:
        raise ValueError(f"scope plan violates its contract: schema_version must be 1, got {plan.get('schema_version')!r}")
    cfg = config or load_config()
    raw_always = plan.get("expected_always")
    if isinstance(raw_always, (list, tuple)) and raw_always:
        items = [dict(item) for item in raw_always if isinstance(item, Mapping) and item.get("workflow") and item.get("name")]
    else:
        items = [{"workflow": wf, "name": name} for wf, name in cfg.expected_always]
    seen: set[tuple[str, str]] = {(i["workflow"], i["name"]) for i in items}
    for entry in plan.get("expected_checks") or ():
        if isinstance(entry, Mapping) and entry.get("workflow") and entry.get("name"):
            pair = (str(entry["workflow"]), str(entry["name"]))
            if pair not in seen:
                seen.add(pair)
                items.append({"workflow": pair[0], "name": pair[1]})
    return tuple(items)
