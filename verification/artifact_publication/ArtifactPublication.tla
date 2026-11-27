---- MODULE ArtifactPublication ----
EXTENDS ArtifactPublicationPolicy

VARIABLES kind, phase, verdict, visible
vars == <<kind, phase, verdict, visible>>

Init == /\ kind \in {"new", "revision"}
        /\ phase = "before"
        /\ verdict = "pending"
        /\ visible = "unchanged"

WriteCandidate == /\ phase = "before"
                  /\ phase' = "reviewing"
                  /\ visible' = Pending[kind]
                  /\ UNCHANGED <<kind, verdict>>

Decide == /\ phase = "reviewing"
          /\ phase' = "decided"
          /\ verdict' \in {"accepted", "rejected", "stopped"}
          /\ UNCHANGED <<kind, visible>>

Settle == /\ phase = "decided"
          /\ phase' = "complete"
          /\ visible' = Settled[kind][verdict]
          /\ UNCHANGED <<kind, verdict>>

Interrupt == /\ phase \in {"reviewing", "decided"}
             /\ phase' = "interrupted"
             /\ UNCHANGED <<kind, verdict, visible>>

Done == /\ phase \in {"complete", "interrupted"}
        /\ UNCHANGED vars

Next == WriteCandidate \/ Decide \/ Settle \/ Interrupt \/ Done
Spec == Init /\ [][Next]_vars
UnacceptedStaysPrivate == verdict # "accepted" => visible = "unchanged"
RejectedPreservesPublished == phase = "complete" /\ verdict \in {"rejected", "stopped"} => visible = "unchanged"
AcceptedPublishes == phase = "complete" /\ verdict = "accepted" => visible = "candidate"
====
