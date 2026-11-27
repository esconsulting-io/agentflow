---------------------------- MODULE OAuthRefresh ----------------------------
EXTENDS Naturals, RefreshOwnership
VARIABLES first, second, expired, dispatches, credential
vars == <<first, second, expired, dispatches, credential>>
Init == /\ first = "idle"
        /\ second = "idle"
        /\ expired = FALSE
        /\ dispatches = 0
        /\ credential = "old"
StartFirst == /\ first = "idle"
              /\ first' = "request"
              /\ dispatches' = 1
              /\ UNCHANGED <<second, expired, credential>>
ExpireLease == /\ first \in {"request", "response"}
               /\ ~expired
               /\ expired' = TRUE
               /\ UNCHANGED <<first, second, dispatches, credential>>
SecondJoins == /\ first # "idle"
               /\ second = "idle"
               /\ LET waits == first # "done" /\ (~expired \/ SerializedThroughCommit) IN
                  /\ second' = IF waits THEN "waiting" ELSE IF first = "done" THEN "done" ELSE "request"
                  /\ dispatches' = IF waits \/ first = "done" THEN dispatches ELSE dispatches + 1
               /\ UNCHANGED <<first, expired, credential>>
FirstResponse == /\ first = "request"
                 /\ first' = "response"
                 /\ UNCHANGED <<second, expired, dispatches, credential>>
FirstCommit == /\ first = "response"
               /\ first' = "done"
               /\ credential' = "fresh"
               /\ UNCHANGED <<second, expired, dispatches>>
WaiterReadsFresh == /\ first = "done"
                    /\ second = "waiting"
                    /\ second' = "done"
                    /\ UNCHANGED <<first, expired, dispatches, credential>>
LateInvalidGrant == /\ first = "done"
                    /\ second = "request"
                    /\ second' = "done"
                    /\ credential' = "needs_reauth"
                    /\ UNCHANGED <<first, expired, dispatches>>
Finished == /\ first = "done"
            /\ second = "done"
            /\ UNCHANGED vars
Next == StartFirst \/ ExpireLease \/ SecondJoins \/ FirstResponse \/ FirstCommit \/ WaiterReadsFresh \/ LateInvalidGrant \/ Finished
Spec == Init /\ [][Next]_vars
OneRefreshPerRotation == dispatches <= 1
FreshGrantRemainsUsable == first = "done" => credential = "fresh"
=============================================================================
