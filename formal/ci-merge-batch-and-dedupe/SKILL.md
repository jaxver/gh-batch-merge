---
name: ci-merge-batch-and-dedupe
description: Formal check of the CI merge-batch queue and heavy workflow dispatch dedupe gate (src/gh_batch_merge/merge_batch.py and workflow heavy-dedupe jobs). A TLA+ model checked with TLC, with a shipped scenario that passes and three regression-replay mutations. Use before or after changing merge_batch._already_decided, collect_units, select_batch, open_candidate, or reconcile.
disable-model-invocation: true
---

# Formal check: CI merge-batch and heavy-dedupe

## Promise

- A member PR whose `head_sha` moved past the batch candidate snapshot is never closed by `reconcile` when the older candidate lands.
- When a batch candidate merges, closes, or is abandoned, `reconcile` clears `queue-batched` from every open member.
- A stale `hold` hint in the `auto_merge` state file never blocks re-evaluation once a new commit moves `head_sha`.
- A `heavy-dedupe` workflow dispatch retry after a failed dispatch for the same `(PR, head_sha)` is never self-skipped by the completed failed run.

## Harm

- Filtering `.conclusion != "cancelled"` instead of `.status != "completed"` lets a completed failed dispatch keep a lower `run_id` than subsequent retries, so `lowest != RUN_ID` permanently self-skips retries for that head.
- Using stale `auto_merge` hints without checking the live head SHA freezes PRs out of batching after new commits arrive.
- Closing a member PR whose `head_sha` moved after candidate assembly would silently discard newer commits.

## Model

`model/CiMergeBatchAndDedupe.tla` (2 PRs, 3 SHA states `1..3`, 2 heavy-dedupe dispatch runs).

| Scenario (`model/*.cfg`) | Expect | Role |
|---|---|---|
| Shipped | pass | All 5 invariants hold across every interleaving |
| MutCompletedRunBlocksRetry | fail | Completed failed run blocks retry (`RetryAfterFailureProceeds`) |
| MutCloseMovedHead | fail | `ReconcileMerged` closes member whose head moved (`NoCloseOnMovedHead`) |
| MutStaleHintFreezesPR | fail | Stale `hold` hint freezes moved head (`MovedHeadReEvaluated`) |

Invariants: `TypeOK`, `NoCloseOnMovedHead`, `NoOrphanedBatchedLabel`, `MovedHeadReEvaluated`, `RetryAfterFailureProceeds`. `model/expected.json` records the expected verdict per scenario.

## Assumptions and bounds

- Bounded to 2 PRs, 3 head SHAs (`1..3`), and 2 heavy-dedupe runs for one `(PR, head_sha)`.
- Hint variables (`hintSha`, `hintAction`) are written once at initialisation and never updated by any action, so every hint is permanently stale after the first `PushNewCommit`. This is a deliberate bound for the scenario, not an oversight.
- `EvaluateHintAndOpenCandidate` models `open_candidate` atomically; a mid-sequence crash between pushing the candidate branch, opening the PR, and labelling members is outside the model boundary.
- `NoOrphanedBatchedLabel` holds at `reconcile` completion boundaries (`~candOpen /\ ~candMerged`).

## Covered code (`COVERAGE.json`)

`COVERAGE.json` lists the covered symbols in `src/gh_batch_merge/merge_batch.py` and the invariants they correspond to.

## Run

```
python3 formal/ci-merge-batch-and-dedupe/scripts/check.py --check-layout  # validate layout
python3 formal/ci-merge-batch-and-dedupe/scripts/check.py --tlc           # run TLC if installed
```

Exit 0 ok; 1 layout error or unexpected TLC verdict; 2 TLC tooling missing (`tlc`/`tlc2` not on `PATH` and `TLC_JAR` not set). Read any counterexample to inspect the shortest trace to the violated invariant.

## Change the behaviour on purpose

1. Edit `model/CiMergeBatchAndDedupe.tla` or a scenario `.cfg`, keep one scenario per broken seam, and update `model/expected.json`.
2. Run `check.py --tlc` with TLC installed; every mutation scenario must fail on its own invariant.
3. Update `COVERAGE.json` to reflect any renamed or added symbols.
