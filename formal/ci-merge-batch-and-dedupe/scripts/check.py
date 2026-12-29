#!/usr/bin/env python3
"""Standalone layout and optional TLC checker for CiMergeBatchAndDedupe.tla."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = "CiMergeBatchAndDedupe.tla"
FAIL_PATTERN = re.compile(r"Invariant \w+ is violated|Temporal properties were violated")
PASS_MARKER = "No error has been found"


def load_scenarios() -> dict[str, dict]:
    return json.loads((ROOT / "model" / "expected.json").read_text(encoding="utf-8"))


def check_layout() -> list[str]:
    problems: list[str] = []
    model_dir = ROOT / "model"
    spec_path = model_dir / SPEC
    if not spec_path.is_file():
        problems.append(f"missing spec: {spec_path.relative_to(ROOT)}")
    for required in ("SKILL.md", "COVERAGE.json", "seeds.json"):
        if not (ROOT / required).is_file():
            problems.append(f"missing {required}")
    scenarios = load_scenarios()
    if not scenarios:
        problems.append("model/expected.json is empty")
    for name in scenarios:
        cfg = model_dir / f"{name}.cfg"
        if not cfg.is_file():
            problems.append(f"missing scenario cfg: model/{name}.cfg")
    extra_cfgs = sorted(p.stem for p in model_dir.glob("*.cfg") if p.stem not in scenarios)
    for name in extra_cfgs:
        problems.append(f"unlisted scenario cfg: model/{name}.cfg")
    return problems


def find_tlc_cmd() -> list[str] | None:
    for binary in ("tlc", "tlc2"):
        if path := shutil.which(binary):
            return [path]
    if (jar := os.environ.get("TLC_JAR")) and Path(jar).is_file() and (java := shutil.which("java")):
        return [java, "-cp", jar, "tlc2.TLC"]
    return None


def run_tlc(scenarios: dict[str, dict]) -> int:
    cmd_prefix = find_tlc_cmd()
    if cmd_prefix is None:
        print("tlc/tlc2 not found on PATH (and TLC_JAR not set); skipping model check.", file=sys.stderr)
        return 2
    model_dir = ROOT / "model"
    status = 0
    for name, meta in scenarios.items():
        cfg = model_dir / f"{name}.cfg"
        proc = subprocess.run(
            [*cmd_prefix, "-deadlock", "-config", str(cfg), str(model_dir / SPEC)],
            cwd=model_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        out = proc.stdout + "\n" + proc.stderr
        passed = PASS_MARKER in out and not FAIL_PATTERN.search(out)
        expected_pass = meta.get("expect") == "pass"
        ok = passed == expected_pass
        print(f"{name}: {'OK' if ok else 'UNEXPECTED'} (expect={meta.get('expect')}, passed={passed})")
        if not ok:
            status = 1
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Check {SPEC} layout and scenarios.")
    parser.add_argument("--list", action="store_true", help="List scenarios from model/expected.json.")
    parser.add_argument("--check-layout", action="store_true", help="Validate spec, cfg, and metadata files.")
    parser.add_argument("--tlc", action="store_true", help="Run TLC against all scenarios if installed.")
    args = parser.parse_args(argv)

    scenarios = load_scenarios()
    if args.list:
        for name, meta in scenarios.items():
            print(f"{name}\t{meta.get('expect', '?')}\t{meta.get('role', '')}")
        return 0

    problems = check_layout()
    if problems:
        for problem in problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 1
    if args.check_layout or not args.tlc:
        print(f"PASS: {ROOT.name} layout OK ({len(scenarios)} scenarios, spec={SPEC})")
        if not args.tlc:
            return 0
    return run_tlc(scenarios)


if __name__ == "__main__":
    raise SystemExit(main())
