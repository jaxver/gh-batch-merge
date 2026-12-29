---------------------------- MODULE ReviewAndAdmission ----------------------------
EXTENDS Naturals

CONSTANTS
    CheckSingleReviewLap,
    CheckGreenTier0ForHeavy,
    CheckSameHeadForMerge,
    CheckRepairCap,
    CheckFailedJobInLapClose

VARIABLES
    live_head,
    verified_head,
    tier0_verdict,
    review_laps_live,
    repair_laps_used,
    job_failed,
    lap_closed,
    heavy_released,
    merged_head

vars == <<
    live_head,
    verified_head,
    tier0_verdict,
    review_laps_live,
    repair_laps_used,
    job_failed,
    lap_closed,
    heavy_released,
    merged_head
>>

Heads == {"H1", "H2"}
Tier0States == {"pending", "green", "red"}
LapConclusions == {"none", "success", "failure"}
MergedStates == {"none", "H1", "H2"}

Done == merged_head = live_head

TypeOK ==
    /\ live_head \in Heads
    /\ verified_head \in Heads
    /\ tier0_verdict \in Tier0States
    /\ review_laps_live \in 0..2
    /\ repair_laps_used \in 0..3
    /\ job_failed \in BOOLEAN
    /\ lap_closed \in LapConclusions
    /\ heavy_released \in BOOLEAN
    /\ merged_head \in MergedStates

Init ==
    /\ live_head = "H1"
    /\ verified_head = "H1"
    /\ tier0_verdict = "pending"
    /\ review_laps_live = 0
    /\ repair_laps_used = 0
    /\ job_failed = FALSE
    /\ lap_closed = "none"
    /\ heavy_released = FALSE
    /\ merged_head = "none"

SetTier0Green ==
    /\ ~Done
    /\ tier0_verdict = "pending"
    /\ verified_head = live_head
    /\ tier0_verdict' = "green"
    /\ UNCHANGED <<live_head, verified_head, review_laps_live, repair_laps_used, job_failed, lap_closed, heavy_released, merged_head>>

SetTier0Red ==
    /\ ~Done
    /\ tier0_verdict = "pending"
    /\ verified_head = live_head
    /\ tier0_verdict' = "red"
    /\ UNCHANGED <<live_head, verified_head, review_laps_live, repair_laps_used, job_failed, lap_closed, heavy_released, merged_head>>

FixTier0 ==
    /\ ~Done
    /\ tier0_verdict = "red"
    /\ verified_head = live_head
    /\ tier0_verdict' = "green"
    /\ UNCHANGED <<live_head, verified_head, review_laps_live, repair_laps_used, job_failed, lap_closed, heavy_released, merged_head>>

DispatchReviewLap ==
    /\ ~Done
    /\ ~heavy_released
    /\ lap_closed = "none"
    /\ review_laps_live < 2
    /\ IF CheckSingleReviewLap THEN review_laps_live = 0 ELSE TRUE
    /\ review_laps_live' = review_laps_live + 1
    /\ job_failed' = FALSE
    /\ lap_closed' = "none"
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, repair_laps_used, heavy_released, merged_head>>

LapJobFails ==
    /\ ~Done
    /\ review_laps_live > 0
    /\ ~job_failed
    /\ job_failed' = TRUE
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, review_laps_live, repair_laps_used, lap_closed, heavy_released, merged_head>>

RunRepair ==
    /\ ~Done
    /\ review_laps_live > 0
    /\ repair_laps_used < 3
    /\ IF CheckRepairCap THEN repair_laps_used < 2 ELSE TRUE
    /\ repair_laps_used' = repair_laps_used + 1
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, review_laps_live, job_failed, lap_closed, heavy_released, merged_head>>

CloseReviewLap ==
    /\ ~Done
    /\ review_laps_live > 0
    /\ review_laps_live' = review_laps_live - 1
    /\ lap_closed' = IF CheckFailedJobInLapClose /\ job_failed THEN "failure" ELSE "success"
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, repair_laps_used, job_failed, heavy_released, merged_head>>

ReleaseHeavy ==
    /\ ~Done
    /\ ~heavy_released
    /\ IF CheckGreenTier0ForHeavy THEN (tier0_verdict = "green" /\ review_laps_live = 0 /\ verified_head = live_head) ELSE TRUE
    /\ heavy_released' = TRUE
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, review_laps_live, repair_laps_used, job_failed, lap_closed, merged_head>>

PushNewHead ==
    /\ merged_head = "none"
    /\ live_head = "H1"
    /\ live_head' = "H2"
    /\ verified_head' = "H2"
    /\ tier0_verdict' = "pending"
    /\ heavy_released' = FALSE
    /\ review_laps_live' = 0
    /\ lap_closed' = "none"
    /\ UNCHANGED <<repair_laps_used, job_failed, merged_head>>

MergeHead ==
    /\ merged_head = "none"
    /\ heavy_released
    /\ tier0_verdict = "green"
    /\ review_laps_live = 0
    /\ IF CheckSameHeadForMerge THEN verified_head = live_head ELSE TRUE
    /\ merged_head' = verified_head
    /\ UNCHANGED <<live_head, verified_head, tier0_verdict, review_laps_live, repair_laps_used, job_failed, lap_closed, heavy_released>>

MergeStaleHead ==
    /\ ~CheckSameHeadForMerge
    /\ merged_head = "none"
    /\ live_head = "H1"
    /\ heavy_released
    /\ tier0_verdict = "green"
    /\ merged_head' = "H1"
    /\ live_head' = "H2"
    /\ UNCHANGED <<verified_head, tier0_verdict, review_laps_live, repair_laps_used, job_failed, lap_closed, heavy_released>>

Next ==
    \/ SetTier0Green
    \/ SetTier0Red
    \/ FixTier0
    \/ DispatchReviewLap
    \/ LapJobFails
    \/ RunRepair
    \/ CloseReviewLap
    \/ ReleaseHeavy
    \/ PushNewHead
    \/ MergeHead
    \/ MergeStaleHead
    \/ (Done /\ UNCHANGED vars)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next) /\ WF_vars(SetTier0Green) /\ WF_vars(FixTier0) /\ WF_vars(CloseReviewLap) /\ WF_vars(ReleaseHeavy) /\ WF_vars(MergeHead)
SpecNoFair == Init /\ [][Next]_vars

Termination == <>Done

AtMostOneLiveReviewLap == review_laps_live <= 1
NeverReleaseHeavyWithoutGreenTier0 == heavy_released => (tier0_verdict = "green" /\ review_laps_live = 0)
NeverMergeStaleHead == merged_head /= "none" => merged_head = live_head
RepairCapNeverExceeded == repair_laps_used <= 2
FailedJobNeverClosesLapSuccess == lap_closed = "success" => ~job_failed
=============================================================================
