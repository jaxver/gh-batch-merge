#!/usr/bin/env python3
"""Unified pure state-transition controller for PR review-loop, heavy admission, and auto-merge."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gh_batch_merge._gh_json import write_github_outputs

REPAIR_STATUS_MAP: dict[str, tuple[str, str]] = {
    "pushed": ("success", "Repair committed and pushed"),
    "clean": ("success", "Repair clean (no changes needed)"),
    "no-op": ("success", "Repair completed with no code changes"),
    "gate-blocked": ("failure", "Repair blocked by pre-push gate (not committed)"),
    "skipped-red": ("failure", "Repair skipped: tier-0 checks red"),
    "rate-limited": ("failure", "Repair push rate-limited; retry pending"),
    "refused": ("failure", "Repair push refused"),
    "capped": ("failure", "Repair hit lap cap"),
}

def evaluate_repair_gate(head_gate_should_run: bool, admission_action: str) -> bool:
    """Return True only when the head gate passed and admission authorizes running the agent."""
    return bool(head_gate_should_run) and admission_action == "run-agent"

def resolve_repair_outcome(
    *,
    admission_outcome: str,
    bounded_result: str,
    gate_blocked: bool,
    push_outcome: str,
    pushed_head: str,
    expected_head: str,
    tier0_blocked: bool,
    rate_limited: bool,
) -> str:
    """Resolve the deterministic repair job outcome from workflow step signals."""
    if admission_outcome:
        return admission_outcome
    if tier0_blocked:
        return "skipped-red"
    if bounded_result == "failure":
        return "failed"
    if gate_blocked:
        return "gate-blocked"
    if rate_limited:
        return "rate-limited"
    if push_outcome == "failure":
        return "refused"
    if bounded_result == "success" and pushed_head and pushed_head != expected_head:
        return "pushed"
    if bounded_result == "success":
        return "no-op"
    return ""

def repair_status_payload(outcome: str) -> tuple[str, str]:
    return REPAIR_STATUS_MAP[outcome] if outcome in REPAIR_STATUS_MAP else (("failure", "Repair did not complete") if not outcome else ("failure", f"Repair failed ({outcome})"))

def close_lap_conclusion(results: Sequence[str]) -> str:
    """Return 'failure' if any lap job failed or was cancelled, else 'success'."""
    for result in results:
        if result in ("failure", "cancelled"):
            return "failure"
    return "success"

def can_dispatch_review_lap(*, active_review_live: bool, same_head: bool) -> bool:
    """At most one live review lap may run for a PR head."""
    if active_review_live:
        return False
    return same_head

def can_release_heavy(*, tier0_verdict: str, active_review_live: bool, same_head: bool) -> bool:
    """Heavy admission requires green tier-0 on the same head and no live review lap."""
    if not same_head or active_review_live:
        return False
    return tier0_verdict == "green"

def can_merge_head(*, verified_head: str, live_head: str, heavy_released: bool, checks_green: bool) -> bool:
    """Auto-merge requires matching head SHAs, released heavy gate, and green checks."""
    if not verified_head or verified_head != live_head:
        return False
    return heavy_released and checks_green

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_gate = sub.add_parser("repair-gate")
    p_gate.add_argument("--head-gate", default=os.environ.get("HEAD_GATE", ""))
    p_gate.add_argument("--admission-action", default=os.environ.get("ADMISSION_ACTION", ""))
    p_outcome = sub.add_parser("repair-outcome")
    for flag, env_key in (("--admission-outcome", "ADMISSION_OUTCOME"), ("--bounded-result", "BOUNDED_RESULT"), ("--gate-blocked", "GATE_BLOCKED"), ("--push-outcome", "PUSH_OUTCOME"), ("--pushed-head", "PUSHED_HEAD"), ("--expected-head", "EXPECTED_HEAD_SHA"), ("--tier0-blocked", "TIER0_BLOCKED"), ("--rate-limited", "RATE_LIMITED")):
        p_outcome.add_argument(flag, default=os.environ.get(env_key, ""))
    sub.add_parser("repair-status").add_argument("--outcome", default=os.environ.get("OUTCOME", ""))
    sub.add_parser("close-lap").add_argument("--results", nargs="*", default=[])
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "repair-gate":
        write_github_outputs({"should_run": "true" if evaluate_repair_gate(args.head_gate == "true", args.admission_action) else "false"})
    elif args.command == "repair-outcome":
        write_github_outputs({"outcome": resolve_repair_outcome(admission_outcome=args.admission_outcome, bounded_result=args.bounded_result, gate_blocked=args.gate_blocked == "true", push_outcome=args.push_outcome, pushed_head=args.pushed_head, expected_head=args.expected_head, tier0_blocked=args.tier0_blocked == "true", rate_limited=args.rate_limited == "true")})
    elif args.command == "repair-status":
        state, desc = repair_status_payload(args.outcome)
        sys.stdout.write(json.dumps({"state": state, "description": desc}) + "\n")
    elif args.command == "close-lap":
        sys.stdout.write(close_lap_conclusion(args.results or [os.environ.get(k, "") for k in ("PREFLIGHT", "NITPICK", "GRUMPY", "REPAIR")]) + "\n")
    else:
        return 2
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
