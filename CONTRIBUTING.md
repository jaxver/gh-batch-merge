# Contributing

Contributions that keep the merge gates deterministic, minimal, and
repository-agnostic are welcome.

## Development Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
```

## Verification

Run all checks before submitting a pull request:

```bash
.venv/bin/pytest -q
uvx ruff@0.17.8 check src tests
python3 formal/user-batch-and-pr-stage/scripts/check.py --check-layout
python3 formal/ci-merge-batch-and-dedupe/scripts/check.py --check-layout
python3 formal/review-and-admission/scripts/check.py --check-layout
uvx reuse lint
```

## Guidelines

- Keep unit tests isolated under `tmp_path` with fake `gh` runners and no network access.
- Avoid repository-specific paths or hardcodes; expose policies through
  `gh-batch-merge.toml`, `[tool.gh-batch-merge]`, or `GH_BATCH_MERGE_*` env vars.
- When changing code covered by a formal model under `formal/`, update the model
  and rerun its `check.py` script.
