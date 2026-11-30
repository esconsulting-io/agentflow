# Persisted conversation turns

`POST /api/v1/conversations` creates the conversation shell with its root agent, origin, title and access policy.
`POST /api/v1/conversations/{conversation_id}/turns` adds input to that existing conversation:

```json
{
  "message_id": "client-owned-exact-id",
  "content": {"message": "Read the evidence", "attachment_ids": ["11111111-1111-4111-8111-111111111111"]},
  "delivery": {"mode": "stream"}
}
```

`content` contains the visible message and attachment/context/prompt inputs. Optional `overrides` uses the canonical
`AgentRuntimeOverrides` model. Omitted override fields keep the current agent defaults; explicit values remain explicit
in the accepted receipt. Optional `agent_id` requests the normal authorized root-agent switch. When omitted, the
conversation's current root agent is used. Origin, title, sharing, retry, regeneration and comparison controls do not
belong to this command. The existing `/agents/{agent_id}/chat` convenience endpoint remains available for its broader
execution protocol, including comparison and cancellation correlation.

Every new command requires an explicit `delivery` object: `{"mode":"stream"}`, `{"mode":"complete"}`, or
`{"mode":"callback","url":"https://receiver.example/callback","secret":"at-least-32-characters-of-signing-secret"}`. <!-- pragma: allowlist secret -->
Each supports strict boolean `verbose`. Callback delivery uses the existing URL policy, encrypted registration and
terminal receipt. Callback secrets and request bearers never become accepted execution input.

`POST /api/v1/conversations/{conversation_id}/turns/{message_id}/regenerate` accepts only a fresh `message_id` and
`delivery`. The server restores the original accepted content, attachment IDs, agent and exact explicit override field
set, then runs normal current-policy admission, cancellation and tail replacement. It creates a fresh user part/run;
original replaced rows and costs remain historical. A repeated regeneration targets the newest active replacement.
Missing/corrupt historical receipts, a replaced source, another actor's receipt, inaccessible attachments and unsettled
descendants cannot authorize a replacement. The caller needs current conversation edit and attachment access; the
stored actor is an integrity check, never delegated authority. Regeneration re-runs tools under current policy and can
repeat their effects, so it differs from safe crash recovery.

Failed-turn retry remains the distinct delivery-only `POST .../turns/{message_id}/retry` contract. It reuses the same
persisted user input and immutable failed attempt, validates accepted input, and creates a new answer run. It retains
its existing strict `stream`/`verbose` body. Regeneration replaces the active tail under current policy; retry preserves
the accepted failed-turn identity. Neither operation infers historical omitted fields from a full default-filled dump.

Local regression: `tests/integration/test_conversation_turn_operations.py` runs actual funded native model HTTP,
PostgreSQL admission, selected-agent changes, attachment authority and repeated streamed/buffered replacements.
