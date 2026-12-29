"""Sticky CI summary comment for one PR head. Informational only."""

from __future__ import annotations

from datetime import datetime

from gh_batch_merge import _tier0
from gh_batch_merge.auto_merge import (
    LANDING_KINDS,
    SUMMARY_MARKER,
    Action,
    CheckRun,
    PrState,
    _expected_checks,
    _proven_latest,
)
from gh_batch_merge.config import Config, load_config


def marker(head: str, kind: str) -> str:
    return f"{SUMMARY_MARKER} v1 head={head} action={kind} -->"


def _parse(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration(check: CheckRun | None) -> int | None:
    if check is None:
        return None
    start, end = _parse(check.started_at), _parse(check.completed_at)
    if start is None or end is None:
        return None
    seconds = int((end - start).total_seconds())
    return seconds if seconds >= 0 else None


def _clock(seconds: int | None) -> str:
    if seconds is None:
        return "not recorded"
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def _waits(state: PrState) -> list[tuple[int, str]]:
    first_start: dict[tuple[int, str, str], datetime] = {}
    for c in state.check_runs:
        start, created = _parse(c.started_at), _parse(c.run_started_at)
        if not c.run_id or start is None or created is None:
            continue
        key = (c.run_id, c.workflow, c.run_started_at)
        if key not in first_start or start < first_start[key]:
            first_start[key] = start
    waits = [
        (int((start - created).total_seconds()), wf)
        for (_, wf, ct), start in first_start.items()
        if (created := _parse(ct)) is not None and start >= created
    ]
    return sorted(waits, reverse=True)


def _cell(value: str) -> str:
    return value.replace("|", "/").replace("\n", " ")


def _is_green(check: CheckRun | None) -> bool:
    return check is not None and check.status == "completed" and check.conclusion == "success"


def _state(check: CheckRun | None) -> str:
    if check is None:
        return "missing"
    return (check.status or "pending") if check.status != "completed" else (check.conclusion or "unknown")


def _verdict(action: Action) -> str:
    return "eligible" if action.kind in LANDING_KINDS else ("skipped" if action.kind == "skip" else "held")


def _names(checks: list[CheckRun]) -> str:
    return ", ".join(f"{c.name} ({c.workflow})" for c in checks) if checks else "none"


def _row(key: tuple[str, str], check: CheckRun | None) -> str:
    link = f"[run]({check.html_url})" if check is not None and check.html_url else "-"
    clock = _clock(_duration(check)) if check is not None else "-"
    return f"| {_cell(key[1])} | {_cell(key[0])} | {_cell(_state(check))} | {clock} | {link} |"


def _time_lines(
    state: PrState,
    expected: tuple[tuple[str, str], ...],
    latest: dict[tuple[str, str], CheckRun],
) -> list[str]:
    waits = _waits(state)
    executing = [d for key in expected if (d := _duration(latest.get(key))) is not None]
    waiting = (
        f"longest {_clock(waits[0][0])} ({_cell(waits[0][1] or 'unnamed workflow')}), "
        f"{_clock(sum(w for w, _ in waits))} in total across {len(waits)} run(s)"
        if waits
        else "not recorded"
    )
    reruns = {c.run_id for c in state.check_runs if c.run_id and c.run_attempt > 1 and not c.run_started_at}
    if reruns:
        waiting += f"; {len(reruns)} rerun(s) not counted"
    return [
        "### Time",
        "",
        f"- Waiting for a runner (run start to its first job start): {waiting}",
        f"- Executing (required checks that finished): {_clock(sum(executing)) if executing else 'not recorded'}",
        "",
    ]


def render(state: PrState, action: Action, *, config: Config | None = None) -> str:
    cfg = config or load_config()
    focused_wf = cfg.focused_workflow
    reuse_proof_name = cfg.matrix_reuse_proof
    reused_checks = frozenset({cfg.focused_check}) | _tier0.MATRIX_REUSED_CHECKS
    latest, expected = _proven_latest(state), _expected_checks(state)
    executed = [latest[k] for k in expected if _is_green(latest.get(k)) and latest[k].name != reuse_proof_name]
    focused_runs = [c for c in latest.values() if c.workflow == focused_wf]
    newest_focused = max(((c.run_id, c.run_attempt) for c in focused_runs), default=(0, 0))
    reuse_proof = next(
        (
            c
            for c in focused_runs
            if c.name == reuse_proof_name and _is_green(c) and (c.run_id, c.run_attempt) == newest_focused
        ),
        None,
    )
    reused = (
        [
            c
            for c in focused_runs
            if (c.run_id, c.run_attempt) == newest_focused
            and (c.name == reuse_proof_name or (c.name in reused_checks and c.conclusion == "skipped"))
        ]
        if reuse_proof is not None
        else []
    )
    omitted = [f"{gate} ({reason})" for gate, chosen, reason in state.scope_jobs if not chosen]
    selected = [f"{gate} ({reason})" for gate, chosen, reason in state.scope_jobs if chosen]
    if reused:
        durations = [_duration(c) for c in reused]
        savings = (
            "not recorded for some reused checks"
            if any(d is None for d in durations)
            else f"{_clock(sum(d for d in durations if d is not None))} of reused check time; source run duration not recorded"
        )
    else:
        savings = "none; no check was reused on this head"
    remaining = (
        "none; every gate is green"
        if action.kind in LANDING_KINDS
        else ("none; this PR is outside auto-merge scope" if action.kind == "skip" else f"first blocking gate: {action.reason}")
    )
    not_green = [key[1] for key in expected if not _is_green(latest.get(key))]
    lines = [
        marker(state.head_sha, action.kind),
        "## CI summary",
        "",
        f"Merge verdict: {_verdict(action)}",
        f"Reason: {action.reason}",
        f"Head: {state.head_sha[:7]}",
        "",
        "### Required checks",
        "",
        "| Check | Workflow | Status | Duration | Run |",
        "| --- | --- | --- | --- | --- |",
        *(_row(key, latest.get(key)) for key in expected),
        "",
        *_time_lines(state, expected, latest),
        "### Tests",
        "",
        f"- Executed: {len(executed)} of {len(expected)} required checks passed",
        f"- Reused: {_names(reused)}",
        f"- Omitted by scope: {'; '.join(omitted) if omitted else 'none'}",
        f"- Selected by scope: {'; '.join(selected) if selected else 'scope plan not available'}",
        "- Per-test counts are not available.",
        "",
        "### Cache savings",
        "",
        f"- {savings}",
        "",
        "### Remaining requirements",
        "",
        f"- {remaining}",
        f"- Required checks not yet green: {', '.join(not_green) if not_green else 'none'}",
        "",
        "Informational only; this comment is never an input to the merge decision.",
    ]
    return "\n".join(lines) + "\n"
