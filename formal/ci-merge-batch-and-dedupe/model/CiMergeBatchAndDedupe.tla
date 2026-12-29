---------------------------- MODULE CiMergeBatchAndDedupe ----------------------------
EXTENDS Naturals

\* CI merge-batch queue (src/gh_batch_merge/merge_batch.py: _already_decided, collect_units, select_batch,
\* build_candidate, open_candidate, reconcile) and heavy-dedupe workflow dispatch gate
\* (heavy-dedupe workflow dispatch gate).
\* PRs: 1..2, head SHAs: 1..3 (0 = none for hints and candidates), dispatch run IDs: 1..2.

CONSTANTS
    DedupeChecksStatus,    \* TRUE: filter .status != "completed"; FALSE: pre-fix .conclusion != "cancelled"
    GuardCloseOnMovedHead, \* TRUE: reconcile closes member only when prSha = candSha; FALSE: closes unconditionally
    HintRespectsHead       \* TRUE: _already_decided ignores hint when hintSha /= prSha; FALSE: stale hint freezes PR

VARIABLES
    prOpen,
    prSha,
    prBatched,
    prSolo,
    hintSha,
    hintAction,
    candOpen,
    candMerged,
    candMembers,
    candSha,
    candVerdict,
    closedWithMovedHead,
    staleHoldBlocked,
    runStatus,
    runConclusion,
    runProceed,
    retryBlockedByCompleted

vars == <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

PRs == 1..2
Runs == 1..2
HintActions == {"none", "hold"}
Verdicts == {"pending", "red"}
RunStatuses == {"idle", "live", "completed"}
Conclusions == {"none", "failure"}

Min2(a, b) == IF a <= b THEN a ELSE b

Eligible(p) ==
    /\ prOpen[p]
    /\ ~prSolo[p]
    /\ IF hintAction[p] = "hold"
       THEN (HintRespectsHead /\ hintSha[p] /= prSha[p])
       ELSE TRUE

TypeOK ==
    /\ prOpen \in [PRs -> BOOLEAN]
    /\ prSha \in [PRs -> 1..3]
    /\ prBatched \in [PRs -> BOOLEAN]
    /\ prSolo \in [PRs -> BOOLEAN]
    /\ hintSha \in [PRs -> 0..3]
    /\ hintAction \in [PRs -> HintActions]
    /\ candOpen \in BOOLEAN
    /\ candMerged \in BOOLEAN
    /\ candMembers \subseteq PRs
    /\ candSha \in [PRs -> 0..3]
    /\ candVerdict \in Verdicts
    /\ closedWithMovedHead \in BOOLEAN
    /\ staleHoldBlocked \in BOOLEAN
    /\ runStatus \in [Runs -> RunStatuses]
    /\ runConclusion \in [Runs -> Conclusions]
    /\ runProceed \in [Runs -> BOOLEAN]
    /\ retryBlockedByCompleted \in BOOLEAN

Init ==
    /\ prOpen = [p \in PRs |-> TRUE]
    /\ prSha = [p \in PRs |-> 1]
    /\ prBatched = [p \in PRs |-> FALSE]
    /\ prSolo = [p \in PRs |-> FALSE]
    /\ hintSha = [p \in PRs |-> 1]
    /\ hintAction = [p \in PRs |-> "hold"]
    /\ candOpen = FALSE
    /\ candMerged = FALSE
    /\ candMembers = {}
    /\ candSha = [p \in PRs |-> 0]
    /\ candVerdict = "pending"
    /\ closedWithMovedHead = FALSE
    /\ staleHoldBlocked = FALSE
    /\ runStatus = [r \in Runs |-> "idle"]
    /\ runConclusion = [r \in Runs |-> "none"]
    /\ runProceed = [r \in Runs |-> FALSE]
    /\ retryBlockedByCompleted = FALSE

PushNewCommit(p) ==
    /\ prOpen[p]
    /\ prSha[p] < 3
    /\ prSha' = [prSha EXCEPT ![p] = @ + 1]
    /\ UNCHANGED <<prOpen, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

EvaluateHintAndOpenCandidate ==
    /\ ~candOpen
    /\ ~candMerged
    /\ IF \E p \in PRs : prOpen[p] /\ ~prSolo[p] /\ hintAction[p] = "hold" /\ hintSha[p] /= prSha[p] /\ ~HintRespectsHead
       THEN staleHoldBlocked' = TRUE
       ELSE staleHoldBlocked' = staleHoldBlocked
    /\ IF \A p \in PRs : Eligible(p)
       THEN /\ candOpen' = TRUE
            /\ candMembers' = PRs
            /\ candSha' = [p \in PRs |-> prSha[p]]
            /\ candVerdict' = "pending"
            /\ prBatched' = [p \in PRs |-> TRUE]
       ELSE UNCHANGED <<candOpen, candMembers, candSha, candVerdict, prBatched>>
    /\ UNCHANGED <<prOpen, prSha, prSolo, hintSha, hintAction, candMerged, closedWithMovedHead, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

CandidateTurnsRed ==
    /\ candOpen
    /\ candVerdict = "pending"
    /\ candVerdict' = "red"
    /\ UNCHANGED <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

CandidateMerges ==
    /\ candOpen
    /\ candVerdict = "pending"
    /\ candOpen' = FALSE
    /\ candMerged' = TRUE
    /\ UNCHANGED <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

ReconcileMerged ==
    /\ candMerged
    /\ candMerged' = FALSE
    /\ prBatched' = [p \in PRs |-> FALSE]
    /\ prOpen' = [p \in PRs |->
        IF p \in candMembers /\ prOpen[p] /\ prBatched[p]
        THEN IF GuardCloseOnMovedHead /\ prSha[p] /= candSha[p]
             THEN TRUE
             ELSE FALSE
        ELSE prOpen[p]]
    /\ closedWithMovedHead' = (
        closedWithMovedHead
        \/ (\E p \in candMembers : prOpen[p] /\ prBatched[p] /\ prSha[p] /= candSha[p] /\ ~GuardCloseOnMovedHead)
       )
    /\ candMembers' = {}
    /\ candSha' = [p \in PRs |-> 0]
    /\ UNCHANGED <<prSha, prSolo, hintSha, hintAction, candOpen, candVerdict, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

ReconcileMovedOrFailed ==
    /\ candOpen
    /\ (candVerdict = "red" \/ (\E p \in candMembers : ~prOpen[p] \/ ~prBatched[p] \/ prSha[p] /= candSha[p]))
    /\ candOpen' = FALSE
    /\ prBatched' = [p \in PRs |-> FALSE]
    /\ prSolo' = [p \in PRs |->
        IF candVerdict = "red" /\ p \in candMembers /\ prOpen[p] /\ prBatched[p] /\ (\A q \in candMembers : prSha[q] = candSha[q])
        THEN TRUE
        ELSE prSolo[p]]
    /\ candMembers' = {}
    /\ candSha' = [p \in PRs |-> 0]
    /\ candVerdict' = "pending"
    /\ UNCHANGED <<prOpen, prSha, hintSha, hintAction, candMerged, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion, runProceed, retryBlockedByCompleted>>

StartDispatch(r) ==
    /\ runStatus[r] = "idle"
    /\ runStatus' = [runStatus EXCEPT ![r] = "live"]
    /\ runConclusion' = [runConclusion EXCEPT ![r] = "none"]
    /\ UNCHANGED <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, runProceed, retryBlockedByCompleted>>

DecideDedupe(r) ==
    /\ runStatus[r] = "live"
    /\ ~runProceed[r]
    /\ LET other == IF r = 1 THEN 2 ELSE 1
           otherBlocks ==
               IF DedupeChecksStatus
               THEN runStatus[other] = "live"
               ELSE runStatus[other] /= "idle"
           lowest == IF otherBlocks THEN Min2(r, other) ELSE r
       IN
       /\ IF lowest = r
          THEN /\ runProceed' = [runProceed EXCEPT ![r] = TRUE]
               /\ retryBlockedByCompleted' = retryBlockedByCompleted
          ELSE /\ runProceed' = runProceed
               /\ retryBlockedByCompleted' = (retryBlockedByCompleted \/ (runStatus[other] = "completed" /\ runConclusion[other] = "failure"))
    /\ UNCHANGED <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, runStatus, runConclusion>>

FinishDispatchFailed(r) ==
    /\ runStatus[r] = "live"
    /\ runStatus' = [runStatus EXCEPT ![r] = "completed"]
    /\ runConclusion' = [runConclusion EXCEPT ![r] = "failure"]
    /\ runProceed' = [runProceed EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<prOpen, prSha, prBatched, prSolo, hintSha, hintAction, candOpen, candMerged, candMembers, candSha, candVerdict, closedWithMovedHead, staleHoldBlocked, retryBlockedByCompleted>>

Next ==
    \/ \E p \in PRs : PushNewCommit(p)
    \/ EvaluateHintAndOpenCandidate
    \/ CandidateTurnsRed
    \/ CandidateMerges
    \/ ReconcileMerged
    \/ ReconcileMovedOrFailed
    \/ \E r \in Runs : StartDispatch(r) \/ DecideDedupe(r) \/ FinishDispatchFailed(r)

Spec == Init /\ [][Next]_vars

NoCloseOnMovedHead == ~closedWithMovedHead

NoOrphanedBatchedLabel ==
    (~candOpen /\ ~candMerged) => (\A p \in PRs : ~prBatched[p])

MovedHeadReEvaluated == ~staleHoldBlocked

RetryAfterFailureProceeds == ~retryBlockedByCompleted

=============================================================================
