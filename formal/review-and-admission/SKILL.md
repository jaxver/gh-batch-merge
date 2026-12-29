---
name: review-and-admission
description: Formal check of the PR review-loop, heavy-admission, and auto-merge coordination (src/gh_batch_merge/review_admission_controller.py, heavy_admission.py, auto_merge.py, repair_admission.py). Use before or after changing review-loop routing, repair outcomes, heavy release gates, or auto-merge head checks.
disable-model-invocation: true
---

# Formal check: CI review-loop and admission

## Promise

- At most one live review lap runs per PR head (`AtMostOneLiveReviewLap`).
- Heavy validation is released only when tier-0 is green on the same head and no review lap is live (`NeverReleaseHeavyWithoutGreenTier0`).
- Auto-merge never commits a stale head SHA (`NeverMergeStaleHead`).
- Repair execution never exceeds `MAX_REPAIR_LAPS` (`RepairCapNeverExceeded`).
- A failed or cancelled lap job never closes the review lap check run as `success` (`FailedJobNeverClosesLapSuccess`).

## Harm

- Duplicate review laps race on PR comments and burn runner quota.
- Releasing heavy validation jobs while tier-0 is red or a repair lap is live wastes runner capacity on stale heads.
- Merging a stale head bypasses tier-0/tier-1 evidence on the live commit.
- Closing a failed review lap as `success` tricks `auto_merge` into treating a broken review loop as covered.

## Statechart

```mermaid
stateDiagram-v2
    [*] --> PendingTier0
    PendingTier0 --> Tier0Green : SetTier0Green
    PendingTier0 --> Tier0Red : SetTier0Red
    Tier0Red --> Tier0Green : FixTier0
    PendingTier0 --> ReviewLapLive : DispatchReviewLap
    Tier0Green --> ReviewLapLive : DispatchReviewLap
    ReviewLapLive --> LapClosed : CloseReviewLap
    LapClosed --> HeavyReleased : ReleaseHeavy [tier0=green and no live lap]
    Tier0Green --> HeavyReleased : ReleaseHeavy [no live lap]
    HeavyReleased --> Merged : MergeHead [verified_head == live_head]
    PendingTier0 --> PendingTier0 : PushNewHead [resets to H2]
    Tier0Green --> PendingTier0 : PushNewHead [resets to H2]
    HeavyReleased --> PendingTier0 : PushNewHead [resets to H2]
    Merged --> [*]
```

## Model

`model/ReviewAndAdmission.tla` models one PR across head revisions `H1` and `H2`, tier-0 verdict, live review-lap count, repair lap count, lap conclusion, heavy release, and merge.

| Scenario (`model/*.cfg`) | Expect | Role |
|---|---|---|
| Shipped | pass | All 5 safety invariants and `Termination` hold |
| NoFair | fail | Witness without weak fairness (`temporal`) |
| MutDoubleReviewLap | fail | Allows concurrent live review laps (`AtMostOneLiveReviewLap`) |
| MutReleaseHeavyOnRedOrLive | fail | Releases heavy without green tier-0 (`NeverReleaseHeavyWithoutGreenTier0`) |
| MutMergeStaleHead | fail | Merges `H1` after `H2` pushed (`NeverMergeStaleHead`) |
| MutExceedRepairCap | fail | Allows repair beyond cap (`RepairCapNeverExceeded`) |
| MutCloseLapSuccessOnFailure | fail | Closes failed lap as `success` (`FailedJobNeverClosesLapSuccess`) |

## Assumptions and bounds

- Bounded to 1 PR, 2 heads (`H1`, `H2`), at most 2 concurrent review laps in mutations, and repair cap `2`.

## Run

```bash
python3 formal/review-and-admission/scripts/check.py
python3 formal/review-and-admission/scripts/check.py --tlc
python3 formal/review-and-admission/scripts/check.py --check-layout
```
