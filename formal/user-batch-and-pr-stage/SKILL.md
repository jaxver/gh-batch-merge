---
name: user-batch-and-pr-stage
description: Formal check of user-level PR batching (src/gh_batch_merge/user_batch.py evaluate_rule_b, adopt_orphaned_batch_branch, refresh_active_batch, reconcile_labels) and abstract PR stage classification. A TLA+ model checked with TLC, with a shipped scenario that passes and five mutation scenarios that fail. Use before or after changing evaluate_rule_b, adopt_orphaned_batch_branch, refresh_active_batch, or reconcile_labels.
disable-model-invocation: true
---

# Formal check: CI user-batch and PR stage

## Promise

- An open `active_batch` blocks `evaluate_rule_b` from returning `should_sail = TRUE` while active.
- An empty dock always blocks sailing (`dock_empty => ~should_sail`).
- With no active batch, reaching `max_branches` holds sailing during `SAIL_GRACE_MINUTES` unless `force = TRUE`; the dock window counts from the previous batch landing (`last_landed_at`) rather than the dock enqueue time.
- `adopt_orphaned_batch_branch` never adopts a stale orphan batch branch older than `STALE_ADOPTION_MAX_AGE_S`.
- Stage classification never classifies a `HELD` or `BATCHED` PR as `GREEN` or `BATCH_READY`.

## Harm

- Adopting a stale orphan batch branch resurrects an old batch over the live dock (safety invariant).
- Sailing while `active_batch` is still open violates Rule B (at most one active batch PR per user).
- Ignoring the grace window causes premature sailing before ready branches finish arriving.
- Reporting `GREEN` or `BATCH_READY` for a `HELD` or `BATCHED` PR causes triage or batching to act on a PR someone else owns or that is already in a batch.

## Model

`model/UserBatchAndPrStage.tla` (single-user dock with `empty`/`partial`/`full` states, grace/window/force flags, orphan batch branch adoption, and abstract PR stage classification).

| Scenario (`model/*.cfg`) | Expect | Role |
|---|---|---|
| Shipped | pass | All 7 invariants hold across every interleaving |
| MutAdoptStaleOrphan | fail | `adopt_orphaned_batch_branch` adopts stale orphan (`StaleOrphanNeverAdopted`) |
| MutSailWhileBatchActive | fail | `evaluate_rule_b` sails while `active_batch` is open (`ActiveBatchBlocksSailing`) |
| MutIgnoreGraceWindow | fail | `evaluate_rule_b` ignores `SAIL_GRACE_MINUTES` (`GraceWindowHoldsThresholdSail`) |
| MutHeldReportsGreen | fail | stage classifier skips hold check (`HeldNeverGreenOrBatchReady`) |
| MutBatchedReportsGreen | fail | stage classifier skips batched-member check (`BatchedNeverGreenOrBatchReady`) |

Invariants: `TypeOK`, `ActiveBatchBlocksSailing`, `EmptyDockBlocksSailing`, `GraceWindowHoldsThresholdSail`, `StaleOrphanNeverAdopted`, `HeldNeverGreenOrBatchReady`, `BatchedNeverGreenOrBatchReady`. `model/expected.json` records the expected verdict per scenario.

## Assumptions and bounds

- Bounded to a single user dock (`empty`, `partial`, `full`), boolean elapsed flags for `SAIL_GRACE_MINUTES` and `window_minutes`, and one orphan branch candidate at a time.
- `StagePR` models stage classification abstractly as a companion consumer contract; non-advisory check failures are abstracted into `pr_checks_pass`.
- An orphan batch branch with no commits ahead of the base (already merged) is skipped before the stale check and is not an orphan candidate.

## Covered code (`COVERAGE.json`)

`COVERAGE.json` lists the covered symbols in `src/gh_batch_merge/user_batch.py` (`evaluate_rule_b`, `refresh_active_batch`, `adopt_orphaned_batch_branch`, `reconcile_labels`).

## Run

```
python3 formal/user-batch-and-pr-stage/scripts/check.py --check-layout  # validate layout
python3 formal/user-batch-and-pr-stage/scripts/check.py --tlc           # run TLC if installed
```

Exit 0 ok; 1 layout error or unexpected TLC verdict; 2 TLC tooling missing (`tlc`/`tlc2` not on `PATH` and `TLC_JAR` not set). Read any counterexample to inspect the shortest trace to the violated invariant.

## Change the behaviour on purpose

1. Edit `model/UserBatchAndPrStage.tla` or a scenario `.cfg`, keep one scenario per broken seam, and update `model/expected.json`.
2. Run `check.py --tlc` with TLC installed; every mutation scenario must fail on its own invariant.
3. Update `COVERAGE.json` to reflect any renamed or added symbols.
