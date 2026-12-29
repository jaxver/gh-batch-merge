# gh-batch-merge

[![CI](https://github.com/jaxver/gh-batch-merge/actions/workflows/ci.yml/badge.svg)](https://github.com/jaxver/gh-batch-merge/actions/workflows/ci.yml)

Part of [agentic-dev-stack](https://github.com/jaxver/agentic-dev-stack).

Speculative PR batching, heavy-validation admission, merge-integrity checking,
and auto-merge gates for GitHub repositories — extracted into a small,
repository-agnostic Python CLI and backed by three TLA+ formal models.

## Why

Running full CI suites on every open pull request wastes runner minutes when
changes queue up. `gh-batch-merge` separates **fast tier-0 checks** (always run
per PR head) from **heavy validation** (admitted only on settled heads or run
once per combined batch branch), while enforcing invariants verified with TLA+:

- At most one active batch PR per user dock, with grace-window sailing and stale-orphan rejection.
- File-disjoint, seam-disjoint CI merge batches with SHA-checked member closure and stale-hint invalidation.
- At most one live review lap per PR head, green tier-0 before heavy release, exact head-SHA equality on merge, bounded repair laps, and failure-preserving lap closeout.

## Architecture

```mermaid
stateDiagram-v2
    [*] --> Docked : branch passes fast tier-0
    Docked --> Sailed : grace elapsed / max branches / window
    Sailed --> HeavyAdmitted : tier-0 green & no live review lap
    HeavyAdmitted --> AutoMergeCheck : heavy status green on head
    AutoMergeCheck --> Merged : verified_head == live_head
    AutoMergeCheck --> Bisect : batch failed
    Bisect --> Docked : culprit evicted
    Merged --> [*]
```

### Package Modules (`src/gh_batch_merge/`)

| Module | Responsibility |
|---|---|
| `user_batch.py` | User-level PR dock, Rule B sailing, orphan branch adoption, label reconciliation |
| `batch_bisect.py` | Culprit identification and eviction for failing batch branches |
| `batch_explain.py` | Human-readable explanation of dock/batch hold reasons |
| `batch_push_guard.py` | Pre-push hook preventing manual pushes to `batch/*` branches |
| `batch_sailed_runs.py` | Cancels superseded active runs when a PR joins a sailed batch |
| `merge_batch.py` | File- and seam-disjoint CI merge-batch candidate selection and reconciliation |
| `merge_integrity.py` | Detects silent line drops, reverts to older versions, and stale overwrites |
| `merge_lock.py` | Cooperative filesystem lock for serialized landings |
| `auto_merge.py` | Gate evaluator and single-landing auto-merge runner |
| `heavy_admission.py` | Per-head heavy validation admission, stack mirroring, and deferral handling |
| `review_admission_controller.py` | Pure admission predicates shared with the formal model |
| `repair_admission.py` | Bounded repair-loop admission decisions (`MAX_REPAIR_LAPS = 2`) |
| `review_loop_state.py` | Reader for structured review-loop state comments |
| `ocr_findings.py` | Parser for review summary findings and post-repair holds |
| `config.py` | `gh-batch-merge.toml` / `[tool.gh-batch-merge]` / `GH_BATCH_MERGE_*` loader |
| `cli.py` | Unified `gh-batch-merge` CLI entry point |

## Formal Models (`formal/`)

Three TLA+ specifications model the core coordination logic alongside mutation
scenarios proving each safety invariant catches real regressions:

| Model | Spec | Scenarios | Safety Invariants |
|---|---|---|---|
| `formal/user-batch-and-pr-stage/` | `UserBatchAndPrStage.tla` | 6 (1 pass, 5 mutations) | `ActiveBatchBlocksSailing`, `EmptyDockBlocksSailing`, `GraceWindowHoldsThresholdSail`, `StaleOrphanNeverAdopted`, `HeldNeverGreenOrBatchReady`, `BatchedNeverGreenOrBatchReady` |
| `formal/ci-merge-batch-and-dedupe/` | `CiMergeBatchAndDedupe.tla` | 4 (1 pass, 3 mutations) | `RetryAfterFailureProceeds`, `NoCloseOnMovedHead`, `MovedHeadReEvaluated`, `NoOrphanedBatchedLabel` |
| `formal/review-and-admission/` | `ReviewAndAdmission.tla` | 7 (1 pass, 1 liveness witness, 5 mutations) | `AtMostOneLiveReviewLap`, `NeverReleaseHeavyWithoutGreenTier0`, `NeverMergeStaleHead`, `RepairCapNeverExceeded`, `FailedJobNeverClosesLapSuccess` |

Check layout (and optionally run TLC if `tlc`/`tlc2` or `TLC_JAR` is available):

```bash
python3 formal/user-batch-and-pr-stage/scripts/check.py --check-layout
python3 formal/ci-merge-batch-and-dedupe/scripts/check.py --check-layout
python3 formal/review-and-admission/scripts/check.py --check-layout
```

Pass `--tlc` to invoke TLC against every scenario in `model/expected.json`.

## Install

Requires Python 3.11+ and the GitHub CLI (`gh`) authenticated for live runs.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
```

## CLI Quickstart

```bash
gh-batch-merge --help
gh-batch-merge batch --help
gh-batch-merge explain --help
gh-batch-merge bisect --help
gh-batch-merge auto-merge --repo owner/repo --dry-run
gh-batch-merge merge-batch --help
gh-batch-merge merge-integrity --help
gh-batch-merge heavy-admission --repo owner/repo --dry-run
gh-batch-merge repair-admission --help
gh-batch-merge push-guard < ref-updates.txt
```

## Configuration

Configure repository-specific workflow names, bot logins, sensitive paths,
integrity acknowledgement paths, and optional setup/accept commands via
`gh-batch-merge.toml`, `[tool.gh-batch-merge]` in `pyproject.toml`, or
`GH_BATCH_MERGE_*` environment variables (dicts use `k=v,...`, pairs use
`wf:name,...`, and commands use shell-style tokens):

```toml
focused_check = "Focused PR validation"
focused_workflow = "validation-gates.yml"
heavy_context = "heavy-validation"
default_bot_login = "github-actions[bot]"
repair_workflow = "pr-review-loop.yml"
acks_path = ".gh-batch-merge/integrity-acks.json"
sensitive_exact_paths = [
    ".github/workflows/",
    ".github/actions/",
    "ruff.toml",
    ".pre-commit-config.yaml",
]
sensitive_path_patterns = [
    "^src/app/.*(?:auth|migration|billing).*\\.py$",
]
known_scope_patterns = []

[heavy_workflows]
"validation-gates.yml" = "Validation Gates"

[aggregate_job_names]
"validation-gates.yml" = "Focused aggregate"
```

## Systemd Auto-Merge Timer

Generic templates live under `ops/`:

- `ops/auto-merge-run.sh.example` — flocked wrapper calling `gh-batch-merge auto-merge`
- `ops/auto-merge.service.example` — oneshot systemd user unit using `%h`
- `ops/auto-merge.timer.example` — 3-minute periodic timer with randomized delay

Copy them into `~/.config/systemd/user/` and `~/.local/share/gh-batch-merge/`,
adjust `AUTO_MERGE_REPO` and `WorkingDirectory`, then run:

```bash
systemctl --user daemon-reload
systemctl --user enable --now auto-merge.timer
```

## Verification

```bash
pytest -q
uvx ruff@0.17.8 check src tests
python3 formal/user-batch-and-pr-stage/scripts/check.py --check-layout
python3 formal/ci-merge-batch-and-dedupe/scripts/check.py --check-layout
python3 formal/review-and-admission/scripts/check.py --check-layout
uvx reuse lint
```

## Related

- [agentic-dev-stack](https://github.com/jaxver/agentic-dev-stack)
- [orca-factory](https://github.com/jaxver/orca-factory)
- [agent-guardrails](https://github.com/jaxver/agent-guardrails)
- [ciDash](https://github.com/jaxver/ciDash)

## License

MIT — see [LICENSE](LICENSE) and [LICENSES/MIT.txt](LICENSES/MIT.txt).
