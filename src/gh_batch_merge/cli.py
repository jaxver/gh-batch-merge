"""Unified CLI entry point for gh-batch-merge."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence

from gh_batch_merge import (
    auto_merge,
    batch_bisect,
    batch_explain,
    batch_push_guard,
    heavy_admission,
    merge_batch,
    merge_integrity,
    repair_admission,
    user_batch,
)

SubcommandFn = Callable[[list[str]], int]


def _run_module_main(fn: Callable[..., int], argv: list[str]) -> int:
    return int(fn(argv))


COMMANDS: dict[str, tuple[str, SubcommandFn]] = {
    "batch": ("Manage user-level PR batching dock, sailing, and status.", lambda a: _run_module_main(user_batch.main, a)),
    "explain": ("Explain why a docked branch or batch is held or ready.", lambda a: _run_module_main(batch_explain.main, a)),
    "bisect": ("Bisect and evict culprit branches from a failing batch.", lambda a: _run_module_main(batch_bisect.main, a)),
    "auto-merge": ("Evaluate and land green PRs under the auto-merge gate.", lambda a: _run_module_main(auto_merge.main, a)),
    "merge-batch": ("Build and reconcile file-disjoint CI merge batches.", lambda a: _run_module_main(merge_batch.main, a)),
    "merge-integrity": ("Verify merge commits do not silently drop or revert lines.", lambda a: _run_module_main(merge_integrity.main, a)),
    "heavy-admission": ("Release or hold heavy PR validation per settled head.", lambda a: _run_module_main(heavy_admission.main, a)),
    "repair-admission": ("Evaluate repair-loop admission and verdicts.", lambda a: _run_module_main(repair_admission.main, a)),
    "push-guard": ("Pre-push hook rejecting manual pushes to batch/* branches.", lambda a: _run_module_main(batch_push_guard.main, a)),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh-batch-merge",
        description="Speculative PR batching, heavy-validation admission, and auto-merge gates for GitHub.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (help_text, _) in COMMANDS.items():
        sub.add_parser(name, help=help_text, add_help=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        build_parser().print_help()
        return 0
    command = args[0]
    entry = COMMANDS.get(command)
    if entry is None:
        print(f"gh-batch-merge: unknown command {command!r}", file=sys.stderr)
        build_parser().print_usage(sys.stderr)
        return 2
    _, handler = entry
    return handler(args[1:])


if __name__ == "__main__":
    raise SystemExit(main())
