#!/usr/bin/env python3
"""Admission decision for the repair-loop job."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Mapping, Sequence

from gh_batch_merge._tier0 import CONCLUSION_CLASSES, resolve_verdict

PENDING_STATES = frozenset({"queued", "in_progress"})
OCR_STATES = frozenset({"none", "success", "failure", "cancelled"}) | PENDING_STATES
TIER0_STATES = frozenset({"green", "red", "blocked", "indeterminate"})
MAX_REPAIR_LAPS = 2
RED_CONCLUSIONS = frozenset(c for c, cls in CONCLUSION_CLASSES.items() if cls in ("actionable", "timeout"))
OUTCOME_STATES = {
    "pushed": "success", "clean": "success", "no-op": "success", "deferred": "deferred:ocr",
    "hold": "held:tier0", "capped": "held:cap", "skipped-red": "skipped:tier0-red",
    "failed": "failure", "gate-blocked": "failure", "refused": "refused:push", "rate-limited": "refused:rate-limit",
}
@dataclass(frozen=True)
class Decision:
    action: str
    ocr_input: str = ""
    tier0_input: str = ""
    def as_dict(self) -> dict[str, str]:
        return {"action": self.action, "ocr_input": self.ocr_input, "tier0_input": self.tier0_input}
def _decide_uncapped(*, is_pr_head: bool, tier0_state: str, ocr_run_state: str, ocr_reread_state: str | None, findings: Mapping[str, bool], repair_laps: int = 0, unconsumed_ocr_findings: bool = False) -> Decision:
    if tier0_state not in TIER0_STATES: raise ValueError(f"unknown tier0_state: {tier0_state!r}")
    if ocr_run_state not in OCR_STATES: raise ValueError(f"unknown ocr_run_state: {ocr_run_state!r}")
    if ocr_reread_state is not None and ocr_reread_state not in OCR_STATES: raise ValueError(f"unknown ocr_reread_state: {ocr_reread_state!r}")
    if not is_pr_head: return Decision("stop")
    if tier0_state in ("blocked", "indeterminate"): return Decision("hold")
    if ocr_reread_state is None and ocr_run_state in PENDING_STATES: return Decision("await-ocr")
    effective = ocr_run_state if ocr_reread_state is None else ocr_reread_state
    if effective in PENDING_STATES: return Decision("deferred")
    tier0_input = "used" if tier0_state == "red" else ""
    if effective == "success":
        if repair_laps > 0: return Decision("clean", "used") if (not unconsumed_ocr_findings and tier0_state != "red") else Decision("run-agent", "used", tier0_input)
        return Decision("clean", "used") if (not any(bool(v) for v in findings.values()) and tier0_state != "red") else Decision("run-agent", "used", tier0_input)
    return Decision("run-agent", {"failure": "failed", "cancelled": "cancelled"}.get(effective, "none"), tier0_input)
def decide(
    *,
    is_pr_head: bool,
    tier0_state: str,
    ocr_run_state: str,
    ocr_reread_state: str | None,
    findings: Mapping[str, bool],
    repair_laps: int = 0,
    unconsumed_ocr_findings: bool = False,
) -> Decision:
    decision = _decide_uncapped(
        is_pr_head=is_pr_head,
        tier0_state=tier0_state,
        ocr_run_state=ocr_run_state,
        ocr_reread_state=ocr_reread_state,
        findings=findings,
        repair_laps=repair_laps,
        unconsumed_ocr_findings=unconsumed_ocr_findings,
    )
    if decision.action == "run-agent" and repair_laps >= MAX_REPAIR_LAPS:
        return Decision("capped", "cap")
    return decision
def outcome_to_state(outcome: str) -> str | None:
    if not outcome: return None
    if outcome not in OUTCOME_STATES: raise ValueError(f"unknown outcome: {outcome!r}")
    return OUTCOME_STATES[outcome]
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("decide", help="JSON on stdin -> {action, ocr_input}")
    sub.add_parser("verdict", help="JSON {evaluated_sha, expected, check_runs} on stdin -> verdict JSON")
    sub.add_parser("outcome-state", help="outcome -> loop state").add_argument("outcome")
    args = parser.parse_args(argv)
    try:
        if args.command == "outcome-state":
            print(outcome_to_state(args.outcome) or "")
        else:
            payload = json.loads(sys.stdin.read())
            if not isinstance(payload, dict): raise ValueError(f"{args.command} expects a JSON object")
            if args.command == "decide":
                out = decide(is_pr_head=bool(payload["is_pr_head"]), tier0_state=str(payload["tier0_state"]), ocr_run_state=str(payload["ocr_run_state"]), ocr_reread_state=payload.get("ocr_reread_state"), findings=payload.get("findings") or {}, repair_laps=int(payload.get("repair_laps") or 0), unconsumed_ocr_findings=bool(payload.get("unconsumed_ocr_findings", False))).as_dict()
            else:
                out = resolve_verdict(evaluated_sha=str(payload["evaluated_sha"]), expected=list(payload.get("expected") or []), check_runs=list(payload.get("check_runs") or []), workflow_runs=list(payload.get("workflow_runs") or []), pr_number=int(payload["pr_number"]) if payload.get("pr_number") is not None else None).as_dict()
            print(json.dumps(out))
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"repair_admission: {exc}", file=sys.stderr)
        return 2
    return 0
if __name__ == "__main__": raise SystemExit(main())
