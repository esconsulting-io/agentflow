# AgentFlow Runtime Contract

This document keeps the code-coupled runtime invariants.

## State Visibility

- User transcript: user messages, final assistant text, artifacts, and explicit
  system events intended for replay in the conversation UI.
- Agent context: transcript plus curated prompt, memory, KB, entity, attachment,
  and parent-agent context selected for the next LLM call.
- Stream-only progress: tool/sub-agent progress events that may be shown live but
  must not become next-turn LLM context unless a tool result explicitly returns it.
- Execution state: tool requests/responses, run rows, markers, metrics, and
  outbox rows used for replay, debugging, retries, and reconnects.
- Observability state: logs, traces, metrics, and LLMObs spans. These are never
  the source of durable conversation truth.
- Explicit `search_current_conversation` retrieval may promote persisted active,
  non-hidden user, assistant, tool, and sub-agent parts into agent context. It
  does not include them automatically. Root agents search all visible execution
  scopes in the current conversation; a sub-agent is restricted to its
  `parent_call_id` scope.

## Cached Result Hydration

`get_cached_result` is complete-or-error. A successful `cr_`, `art_`, or
persisted `call_` lookup returns the complete resolved value only when it fits
the model-history character, key, item, and depth budget. Otherwise it raises
non-retryable `CachedResultTooLarge` and leaves the durable source intact.
Callers must use the source-specific narrower-query, artifact, or persisted
timeline recovery instead of retrying the same cache ID.

## Child Message Delivery

A child transcript part and its wake outbox row commit in one transaction.
Outbox application creates a deterministic durable batch job before deleting
the outbox row. Post-commit dispatch reduces latency; the batch worker is the
crash fallback. A failed parent wake is retried within the bounded job retry
budget and must never be persisted as a successful wake.

## Conversation Runs

Every root chat turn has at most one active `conversation_runs` row per
`conversation_id` + `message_id`.

- `queued` / `running`: execution is active or waiting to start.
- `waiting_for_user`: execution is blocked on a user approval/question.
- `completed`: final response was produced.
- `failed`: execution ended due to a system or tool failure.
- `cancelled`: user or caller intentionally cancelled execution.

Retries with the same `conversation_id` + `message_id` must never create a second
user message. They should either reconnect to the existing run/history or return
a deliberate non-500 duplicate response.

## Events And Markers

All streamed events carry call identity and deterministic sequence ordering when
persisted. Nested tool/sub-agent events are internal by default unless they are
user-interaction events or explicitly live progress. Every pending approval or
question event must project exactly one active conversation marker, including
background sub-agent execution.

### Chat stream transport

The OpenAPI responses for chat and run replay identify the decoded SSE data
object with `text/event-stream.x-sse-data-schema`. The referenced
`RunStreamEvent` schema distinguishes execution events, acceptance, run start,
subscriber detach, duplicate-submit recovery and cancellation. Execution
content stays specific to the producing agent or tool.

Use the run event URL in the acceptance or start payload to follow the same run.
Send its last SSE `id` as `Last-Event-ID` on reconnect. The producer's `seq`
orders execution events and can differ from the journal position.
On HTTP 410 or subscriber detach, reload the conversation snapshot. The journal
retains up to 8,192 frames for one hour after the latest write.

The retained stream carries the run and conversation IDs on every replayed frame, including
when reconnecting after admission. The live journal adds the run ID once the run is assigned.
The SPA consumes `RunStreamEvent` from its generated public HTTP component types. Refresh it
with the [HTTP consumer contract workflow](operations/http-consumer-contracts.md).

### Durable conversation recovery transport

`GET /conversations/{conversation_id}/stream` publishes its decoded data as the
`ConversationStreamEvent` discriminated schema through the same `x-sse-data-schema`
media extension. The route emits only snapshot, update and complete envelopes;
HTTP remains `text/event-stream`, not a second JSON response format. The HTTP
handoff validates/serializes these models and closes the underlying observer on
teardown. Metadata, runs and markers reuse the canonical JSON DTOs; rendered
message and tool content keeps the timeline's flexible JSON contract.

Reconnect always starts with a current full snapshot. Updates carry changed
messages plus a `ConversationStreamPartDelta` status/feedback patch, not a full
conversation part; a patch need not include `conversation_id` or execution input.
Readers must merge patches into retained part fields, not discard prior content.
The SDK continues decoding historical full parts when that older producer shape
is present. `seq` is the durable maximum part sequence and can stay unchanged
across snapshot/update/complete. Deduplicate by the opaque `event_id` (also the
SSE `id`); the complete sentinel has its own `:complete` suffix.

The real PostgreSQL HTTP/SSE regression in
`tests/integration/test_conversation_stream_wire.py` qualifies every emitted
frame against the exported schema and preserves deeply nested tool input. The
SDK's recovery reducer test covers same-sequence distinct frames, minimal
patches, existing content retention and historical full-part/date decoding.

## Attachments

Attachment access requires tenant scope plus one of:

- access to the linked conversation
- the user who uploaded an unlinked attachment
- explicit tenant-admin scope

Tenant match alone is not an authorization grant.

## Provider Request Assembly

Shared LLM defaults must be valid for their model and default reasoning effort.
GPT-5.4 only accepts `temperature` and `top_p` with reasoning effort `none`.
AgentFlow's fixed temperature field is omitted by Responses request assembly,
and the default agent configuration does not add `top_p` or penalty overrides.

Provider adapters must not silently repair invalid persisted or per-call
settings. Agent Lab, main chat, and sub-agent execution share the same defaults,
and regression coverage must follow those defaults through agent request
assembly rather than assert a provider mock in isolation.


## Reading and stopping a run

Use the server-issued run ID from the start event to read the lifecycle row with
`GET /api/v1/runs/{run_id}` or request a stop with
`POST /api/v1/runs/{run_id}/cancel`. Follow the event's `run_events_url` to
reconnect. Sending the last received SSE ID in `Last-Event-ID` resumes the
same execution. If the journal returns 410, read the conversation snapshot.

A workflow that needs to cancel before receiving a run ID can prepare its
client request with `POST /api/v1/runs/client-request/prepare`. Submit the
returned scope and execution identity to `POST /api/v1/runs/client-request/cancel`.
The cancellation receipt records whether producer draining has finished.
