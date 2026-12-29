"""Reject git pushes that move a batch branch without gh-batch-merge driving them."""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from gh_batch_merge.config import load_config

BATCH_PUSH_MARKER = load_config().batch_push_marker
BATCH_BRANCH_REF = re.compile(r"refs/heads/batch/.+")


def batch_push_active(marker: str | None = None) -> bool:
    return os.environ.get(marker or BATCH_PUSH_MARKER) == "1"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh-batch-merge push-guard",
        description="Pre-push hook rejecting manual pushes to batch/* branches (reads ref updates from stdin).",
    )
    parser.add_argument("--repo-dir", type=Path, default=None, help="Repository root for loading config.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    marker = load_config(args.repo_dir).batch_push_marker if args.repo_dir is not None else BATCH_PUSH_MARKER
    for fields in (line.split() for line in sys.stdin.read().splitlines() if line.strip()):
        remote_ref = fields[2] if len(fields) > 2 else fields[0]
        if BATCH_BRANCH_REF.fullmatch(remote_ref) and not batch_push_active(marker):
            print(
                f"batch branch pushes only via gh-batch-merge; rerun `gh-batch-merge batch tick` instead of pushing {remote_ref} by hand",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
