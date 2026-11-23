---------------------------- MODULE Maintenance ----------------------------
EXTENDS Naturals, FiniteSets, MaintenancePolicy

CONSTANTS Workers, MaxClaims, ReplayRejectedBug
VARIABLES owner, generation, frozen, application, settled, completed, handled,
          phase, tokens, failures, rejectedParked, operation

vars == <<owner, generation, frozen, application, settled, completed, handled,
          phase, tokens, failures, rejectedParked, operation>>

Init ==
    /\ owner = 0
    /\ generation = 0
    /\ frozen = FALSE
    /\ application = FALSE
    /\ settled = FALSE
    /\ completed = FALSE
    /\ handled = FALSE
    /\ phase = [w \in Workers |-> "idle"]
    /\ tokens = [w \in Workers |-> 0]
    /\ failures = 0
    /\ rejectedParked = FALSE
    /\ operation \in {"memory", "wiki"}

Owns(w) == owner = w /\ tokens[w] = generation
Code == (IF frozen THEN 1 ELSE 0) + (IF application THEN 2 ELSE 0) + (IF settled THEN 4 ELSE 0)

Claim(w) ==
    /\ owner = 0 /\ ~completed /\ generation < MaxClaims /\ failures < MaxFailures
    /\ phase[w] \in {"idle", "done"}
    /\ owner' = w /\ generation' = generation + 1
    /\ tokens' = [tokens EXCEPT ![w] = generation + 1]
    /\ phase' = [phase EXCEPT ![w] = "claimed"]
    /\ UNCHANGED <<frozen, application, settled, completed, handled, failures, rejectedParked, operation>>

Freeze(w) ==
    /\ Owns(w) /\ phase[w] = "claimed"
    /\ frozen' = TRUE /\ phase' = [phase EXCEPT ![w] = "frozen"]
    /\ UNCHANGED <<owner, generation, application, settled, completed, handled, tokens, failures, rejectedParked, operation>>

Dispatch(w) ==
    /\ Owns(w) /\ phase[w] = "frozen"
    /\ phase' = [phase EXCEPT ![w] = "dispatched"]
    /\ UNCHANGED <<owner, generation, frozen, application, settled, completed, handled, tokens, failures, rejectedParked, operation>>

SettleProvider(w) ==
    /\ Owns(w) /\ phase[w] = "dispatched"
    /\ settled' = TRUE /\ phase' = [phase EXCEPT ![w] = "response"]
    /\ UNCHANGED <<owner, generation, frozen, application, completed, handled, tokens, failures, rejectedParked, operation>>

ApplyOrValidateNoOp(w) ==
    /\ Owns(w) /\ phase[w] = "response"
    /\ application' = TRUE /\ handled' = TRUE
    /\ phase' = [phase EXCEPT ![w] = "applied"]
    /\ UNCHANGED <<owner, generation, frozen, settled, completed, tokens, failures, rejectedParked, operation>>

RejectResponse(w) ==
    /\ operation = "memory" /\ Owns(w) /\ phase[w] = "response"
    /\ phase' = [phase EXCEPT ![w] = "done"]
    /\ rejectedParked' = (ReplayRejectedBug \/ ~RejectedReleases)
    /\ owner' = IF ReplayRejectedBug \/ ~RejectedReleases THEN owner ELSE 0
    /\ frozen' = IF ReplayRejectedBug \/ ~RejectedReleases THEN frozen ELSE FALSE
    /\ settled' = IF ReplayRejectedBug \/ ~RejectedReleases THEN settled ELSE FALSE
    /\ failures' = IF ReplayRejectedBug \/ ~RejectedReleases THEN failures ELSE failures + 1
    /\ UNCHANGED <<generation, application, completed, handled, tokens, operation>>

Finish(w) ==
    /\ Owns(w) /\ phase[w] = "applied" /\ application
    /\ completed' = TRUE /\ owner' = 0
    /\ phase' = [phase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<generation, frozen, application, settled, handled, tokens, failures, rejectedParked, operation>>

Crash(w) ==
    /\ phase[w] \notin {"idle", "done", "dead"}
    /\ phase' = [phase EXCEPT ![w] = "dead"]
    /\ UNCHANGED <<owner, generation, frozen, application, settled, completed, handled, tokens, failures, rejectedParked, operation>>

ReconcileComplete ==
    /\ owner # 0 /\ <<operation, Code>> \in CompleteCases
    /\ completed' = TRUE /\ owner' = 0
    /\ UNCHANGED <<generation, frozen, application, settled, handled, phase, tokens, failures, rejectedParked, operation>>

ReconcileRelease ==
    /\ owner # 0 /\ <<operation, Code>> \in ReleaseCases
    /\ owner' = 0 /\ frozen' = FALSE /\ application' = FALSE /\ settled' = FALSE
    /\ failures' = failures + 1
    /\ UNCHANGED <<generation, completed, handled, phase, tokens, rejectedParked, operation>>

Next ==
    \/ \E w \in Workers : Claim(w)
    \/ \E w \in Workers : Freeze(w)
    \/ \E w \in Workers : Dispatch(w)
    \/ \E w \in Workers : SettleProvider(w)
    \/ \E w \in Workers : ApplyOrValidateNoOp(w)
    \/ \E w \in Workers : RejectResponse(w)
    \/ \E w \in Workers : Finish(w)
    \/ \E w \in Workers : Crash(w)
    \/ ReconcileComplete
    \/ ReconcileRelease
    \/ UNCHANGED vars

CompletionHasApplication == completed => handled
RejectedResponsesRelease == ~rejectedParked
NoUnfrozenDispatch == \A w \in Workers : (Owns(w) /\ phase[w] = "dispatched") => frozen
RetryBudget == failures <= MaxFailures
=============================================================================
