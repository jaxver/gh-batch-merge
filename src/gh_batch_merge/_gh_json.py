from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


def run_cmd(cmd: Sequence[str], *, timeout: float | None = None, text: bool = True, check: bool = False) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(list(cmd), capture_output=True, text=text, timeout=timeout, check=check)
def json_docs(text: str) -> list[Any]:
    decoder, docs, idx, text = json.JSONDecoder(), [], 0, text.strip()
    while idx < len(text):
        doc, idx = decoder.raw_decode(text, idx)
        docs.append(doc)
        while idx < len(text) and text[idx].isspace():
            idx += 1
    return docs
def paged_items(text: str, key: str | None = None) -> list[Any]:
    items: list[Any] = []
    for doc in json_docs(text):
        if isinstance(doc, list):
            items.extend(doc)
        elif key is not None:
            items.extend(doc.get(key, []))
        elif key is None:
            items.append(doc)
    return items
def same_sha(a: str | None, b: str | None) -> bool:
    if not a or not b: return False
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 7 and long_.startswith(short)
def write_github_outputs(pairs: Mapping[str, str], output_path: Path | str | None = None) -> None:
    target = Path(output_path) if output_path is not None else (Path(p) if (p := os.environ.get("GITHUB_OUTPUT", "")) else None)
    block = "".join(f"{k}={v}\n" for k, v in pairs.items())
    if target is not None:
        with target.open("a", encoding="utf-8") as fh:
            fh.write(block)
    elif output_path is None:
        sys.stdout.write(block)
def default_runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return run_cmd(args, timeout=120)
def gh_with_retry(args: Sequence[str], error_label: str, runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = default_runner, sleep_fn: Callable[[float], None] = time.sleep) -> str:
    last_error = ""
    for attempt in range(1, 4):
        proc = runner(["gh", *args])
        if proc.returncode == 0: return proc.stdout
        last_error = proc.stderr.strip() or proc.stdout.strip()
        if attempt < 3:
            sleep_fn(float(3 * attempt))
    raise RuntimeError(f"{error_label} (gh failed after 3 attempts): {last_error}")
def gh_paginated_list(endpoint: str, error_label: str, runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = default_runner) -> list[dict[str, Any]]:
    raw = gh_with_retry(["api", endpoint, "--paginate", "--slurp"], error_label, runner=runner)
    if not raw.strip() or not isinstance(parsed := json.loads(raw), list): return []
    return [r for entry in parsed for r in (entry if isinstance(entry, list) else [entry]) if isinstance(r, dict)]
