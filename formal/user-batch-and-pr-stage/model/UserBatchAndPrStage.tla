---------------------------- MODULE UserBatchAndPrStage ----------------------------
EXTENDS Naturals

\* CI user-level PR batching (src/gh_batch_merge/user_batch.py: evaluate_rule_b,
\* adopt_orphaned_batch_branch, refresh_active_batch, reconcile_labels)
\* and abstract PR stage classification.

CONSTANTS
    CheckActiveBatch,    \* TRUE: evaluate_rule_b gates on active_batch /= "none"
    RespectGraceWindow,  \* TRUE: evaluate_rule_b holds threshold sail during SAIL_GRACE_MINUTES
    RejectStaleOrphan,   \* TRUE: adopt_orphaned_batch_branch skips stale orphan branches
    CheckHeldFirst,      \* TRUE: stage classifier checks hold state before checks/labels
    CheckBatchedMember   \* TRUE: stage classifier returns BATCHED for batch-queued/batch-sailed members

VARIABLES
    active_batch,
    dock_state,
    grace_elapsed,
    window_elapsed,
    force,
    should_sail,
    orphan_present,
    orphan_stale,
    adopted,
    queued_label,
    sailed_label,
    pr_held,
    pr_checks_pass,
    pr_has_batch_label,
    pr_batched_member,
    pr_stage

vars == <<
    active_batch,
    dock_state,
    grace_elapsed,
    window_elapsed,
    force,
    should_sail,
    orphan_present,
    orphan_stale,
    adopted,
    queued_label,
    sailed_label,
    pr_held,
    pr_checks_pass,
    pr_has_batch_label,
    pr_batched_member,
    pr_stage
>>

ActiveBatches == {"none", "opened", "orphan"}
DockStates == {"empty", "partial", "full"}
Stages == {"INIT", "HELD", "RED", "BATCHED", "GREEN", "BATCH_READY"}

dock_empty == dock_state = "empty"
dock_full == dock_state = "full"

TypeOK ==
    /\ active_batch \in ActiveBatches
    /\ dock_state \in DockStates
    /\ grace_elapsed \in BOOLEAN
    /\ window_elapsed \in BOOLEAN
    /\ force \in BOOLEAN
    /\ should_sail \in BOOLEAN
    /\ orphan_present \in BOOLEAN
    /\ orphan_stale \in BOOLEAN
    /\ adopted \in BOOLEAN
    /\ queued_label \in BOOLEAN
    /\ sailed_label \in BOOLEAN
    /\ pr_held \in BOOLEAN
    /\ pr_checks_pass \in BOOLEAN
    /\ pr_has_batch_label \in BOOLEAN
    /\ pr_batched_member \in BOOLEAN
    /\ pr_stage \in Stages

Init ==
    /\ active_batch = "none"
    /\ dock_state = "empty"
    /\ grace_elapsed = FALSE
    /\ window_elapsed = FALSE
    /\ force = FALSE
    /\ should_sail = FALSE
    /\ orphan_present = FALSE
    /\ orphan_stale = FALSE
    /\ adopted = FALSE
    /\ queued_label = FALSE
    /\ sailed_label = FALSE
    /\ pr_held = FALSE
    /\ pr_checks_pass = TRUE
    /\ pr_has_batch_label = FALSE
    /\ pr_batched_member = FALSE
    /\ pr_stage = "INIT"

EnqueueToPartial ==
    /\ dock_state = "empty"
    /\ dock_state' = "partial"
    /\ grace_elapsed' = FALSE
    /\ should_sail' = FALSE
    /\ UNCHANGED <<active_batch, window_elapsed, force, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

EnqueueToFull ==
    /\ dock_state = "partial"
    /\ dock_state' = "full"
    /\ grace_elapsed' = FALSE
    /\ should_sail' = FALSE
    /\ UNCHANGED <<active_batch, window_elapsed, force, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

AdvanceGrace ==
    /\ dock_state = "full"
    /\ ~grace_elapsed
    /\ grace_elapsed' = TRUE
    /\ should_sail' = FALSE
    /\ UNCHANGED <<active_batch, dock_state, window_elapsed, force, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

AdvanceWindow ==
    /\ dock_state /= "empty"
    /\ ~window_elapsed
    /\ window_elapsed' = TRUE
    /\ should_sail' = FALSE
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, force, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

ToggleForce ==
    /\ force' = ~force
    /\ should_sail' = FALSE
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

EvaluateRuleB ==
    /\ should_sail' =
        IF CheckActiveBatch /\ active_batch /= "none"
           THEN FALSE
           ELSE IF dock_empty
           THEN FALSE
           ELSE IF force
           THEN TRUE
           ELSE IF dock_full
           THEN (IF RespectGraceWindow THEN grace_elapsed ELSE TRUE)
           ELSE window_elapsed
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, force, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

Sail ==
    /\ should_sail
    /\ active_batch = "none"
    /\ ~dock_empty
    /\ active_batch' = "opened"
    /\ dock_state' = "empty"
    /\ grace_elapsed' = FALSE
    /\ window_elapsed' = FALSE
    /\ should_sail' = FALSE
    /\ queued_label' = FALSE
    /\ sailed_label' = TRUE
    /\ UNCHANGED <<force, orphan_present, orphan_stale, adopted, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

SpawnOrphan(stale) ==
    /\ ~orphan_present
    /\ ~adopted
    /\ orphan_present' = TRUE
    /\ orphan_stale' = stale
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, force, should_sail, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

AdoptOrphan ==
    /\ orphan_present
    /\ active_batch = "none"
    /\ ~dock_empty
    /\ IF RejectStaleOrphan /\ orphan_stale
       THEN /\ orphan_present' = FALSE
            /\ orphan_stale' = FALSE
            /\ UNCHANGED <<active_batch, dock_state, should_sail, adopted>>
       ELSE /\ active_batch' = "orphan"
            /\ dock_state' = "empty"
            /\ should_sail' = FALSE
            /\ adopted' = TRUE
            /\ UNCHANGED <<orphan_present, orphan_stale>>
    /\ UNCHANGED <<grace_elapsed, window_elapsed, force, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

RefreshActiveBatch ==
    /\ active_batch /= "none"
    /\ active_batch' = "none"
    /\ sailed_label' = FALSE
    /\ adopted' = FALSE
    /\ orphan_stale' = FALSE
    /\ should_sail' = FALSE
    /\ window_elapsed' = FALSE
    /\ UNCHANGED <<dock_state, grace_elapsed, force, orphan_present, queued_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

ReconcileLabels ==
    /\ queued_label' = (~dock_empty)
    /\ sailed_label' = (active_batch /= "none")
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, force, should_sail, orphan_present, orphan_stale, adopted, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member, pr_stage>>

SetPrFacts(held, checksPass, hasBatch, batchedMember) ==
    /\ pr_held' = held
    /\ pr_checks_pass' = checksPass
    /\ pr_has_batch_label' = hasBatch
    /\ pr_batched_member' = batchedMember
    /\ pr_stage' = "INIT"
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, force, should_sail, orphan_present, orphan_stale, adopted, queued_label, sailed_label>>

StagePR ==
    /\ pr_stage' =
        IF CheckHeldFirst /\ pr_held
        THEN "HELD"
        ELSE IF ~pr_checks_pass
        THEN "RED"
        ELSE IF CheckBatchedMember /\ pr_batched_member
        THEN "BATCHED"
        ELSE IF pr_has_batch_label
        THEN "GREEN"
        ELSE "BATCH_READY"
    /\ UNCHANGED <<active_batch, dock_state, grace_elapsed, window_elapsed, force, should_sail, orphan_present, orphan_stale, adopted, queued_label, sailed_label, pr_held, pr_checks_pass, pr_has_batch_label, pr_batched_member>>

Next ==
    \/ EnqueueToPartial
    \/ EnqueueToFull
    \/ AdvanceGrace
    \/ AdvanceWindow
    \/ ToggleForce
    \/ EvaluateRuleB
    \/ Sail
    \/ \E s \in BOOLEAN : SpawnOrphan(s)
    \/ AdoptOrphan
    \/ RefreshActiveBatch
    \/ ReconcileLabels
    \/ \E h, c, b, m \in BOOLEAN : SetPrFacts(h, c, b, m)
    \/ StagePR

Spec == Init /\ [][Next]_vars

ActiveBatchBlocksSailing ==
    active_batch /= "none" => ~should_sail

EmptyDockBlocksSailing ==
    dock_empty => ~should_sail

GraceWindowHoldsThresholdSail ==
    (active_batch = "none" /\ dock_full /\ ~grace_elapsed /\ ~force) => ~should_sail

StaleOrphanNeverAdopted ==
    orphan_stale => ~adopted

HeldNeverGreenOrBatchReady ==
    pr_held => pr_stage \notin {"GREEN", "BATCH_READY"}

BatchedNeverGreenOrBatchReady ==
    pr_batched_member => pr_stage \notin {"GREEN", "BATCH_READY"}

=============================================================================
