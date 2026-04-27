# Streaming & Failure Resilience Review

Fresh current-tree assessment for assistant-response SSE, artifact streaming, cancellation/disconnects, model/tool failure behavior, partial persistence, DB state transitions, error event shape, and recovery.

## Executive Assessment

AgentFlow has moved in the right direction since earlier streaming reviews: the SSE wrapper now emits a standardized error event on wrapper-level exceptions, disconnects attempt to cancel the root call, artifact middleware has explicit partial-artifact rescue hooks, and the highest-risk completed tool/pre-tool writes now go through a durable `persistence_outbox` instead of raw fire-and-forget.

The remaining production-readiness gap is narrower but important: assistant response text is still persisted only after a complete chat turn. Tokens already emitted to the client during a final response can vanish from `conversation_parts` if the model stream raises, the SSE connection times out, the user cancels, or the client disconnects before `_process_chat_turn()` yields its final `ChatTurnResult`. The DB then records either a generic error/cancel row or nothing for the visible partial content, so the turn is not recoverable as "partial but resumable."

The right structural boundary is not more bespoke endpoint handling. Streaming durability should live in a smaller message-state/runner primitive that owns: append streamed assistant deltas, mark partial/final/error/cancelled, and drive SSE/outbox from that durable state. The current outbox is useful and should stay, but it protects write intents after a logical segment exists; it does not create a recoverable assistant segment while the LLM stream is still in progress.

## Prioritized Findings

### P0 - Visible assistant tokens are lost on mid-stream LLM failure, timeout, cancel, or disconnect

`Agent.chat()` streams content deltas immediately as chunks arrive (`framework/agents/agent.py:779-832`). `_process_chat_turn()` accumulates those deltas in local memory (`framework/agents/agent.py:987-1068`) and only returns a `ChatTurnResult` after the model stream reaches the final orchestration delta (`framework/agents/agent.py:1074-1084`). Persistence for final assistant content happens later, after that completed result (`framework/agents/agent.py:1580-1597`; helper at `framework/agents/agent.py:1841-1870`).

If the provider stream raises between any emitted delta and the final result, the exception bubbles into `Executable.run()`, which persists a generic `"**Error**"` row for root agents (`framework/models/executable.py:686-730`) and yields an error event. The already-seen assistant text is not persisted. Cancellation is similar: `OperationCancelled` writes an empty cancelled row (`framework/models/executable.py:638-679`) rather than the partial content emitted before cancellation.

Why this matters: refresh/history rebuild loses text the user already saw, and the system has no durable marker saying "partial assistant response, recoverable/resumable." This is the core assistant-response SSE readiness blocker.

Proposed action: **structural sign-off.** Introduce a durable assistant message state primitive, not another ad hoc catch block. It should create/update one assistant response part during streaming, append or checkpoint deltas idempotently, and transition status through `streaming -> completed | failed_partial | cancelled_partial`. SSE should become a projection of this state. This also gives recovery/resume code a clear place to reason from.

### P0 - Client disconnect closes the generator before the cooperative cancel path can persist partial state

The SSE wrapper cancels the root call and then closes the event generator on disconnect (`framework/utils/sse.py:405-418`, `framework/utils/sse.py:318-337`). The cancellation registry token is cooperative (`framework/cancellation.py:120-143`), but `event_generator.aclose()` can inject generator shutdown before the agent loop naturally observes the token and raises `OperationCancelled`. In that path, the `OperationCancelled` handler that writes a cancelled row (`framework/models/executable.py:638-679`) is not guaranteed to run; even when it does, it records only an empty cancelled segment.

Why this matters: browser tab closes, mobile network drops, and ALB disconnects are common. The current behavior optimizes compute cancellation, but not durable turn recovery.

Proposed action: **structural sign-off.** The stream owner should explicitly finalize the durable assistant message state on disconnect/timeout using the last persisted delta checkpoint, independent of whether the Python async generator unwinds through `OperationCancelled`.

### P1 - Artifact rescue does not run when the upstream LLM stream itself raises mid-tag

Artifact middleware can rescue partial artifacts when `process_chunk()` fails (`framework/agents/agent.py:783-811`) and when normal stream end reaches `flush()` with an incomplete tag (`framework/agents/agent.py:864-880`; `framework/streaming/artifact_middleware.py:1438-1452`). The middleware also has a documented `rescue_on_exception()` method for stream exceptions (`framework/streaming/artifact_middleware.py:235-260`) that persists partial artifact content and marks the artifact error/incomplete (`framework/streaming/artifact_middleware.py:1119-1176`).

However, `Agent.chat()` has no `try/except/finally` around `async for chunk in stream_generator` to call `artifact_middleware.rescue_on_exception()` when the provider stream raises, times out during iteration, or is cancelled. In those cases, buffered artifact XML can be lost or left without the incomplete/error transition despite the rescue primitive existing.

Proposed action: **localized cleanup, then structural alignment.** Add a narrow rescue wrapper around model-stream iteration now. Longer term, artifact partial state should be driven by the same durable message runner so text and artifact failure transitions cannot diverge.

### P1 - Some model/agent error paths emit error events without durable assistant error rows

The generic `Executable.run()` exception path persists a root error row (`framework/models/executable.py:706-730`), but several explicit agent-level error branches yield `Event.error` and return from `_do()` without recording an assistant error part: service unavailable at startup (`framework/agents/agent.py:1137-1148`), empty LLM response (`framework/agents/agent.py:1621-1663`), and max-turn exhaustion (`framework/agents/agent.py:1682-1692`). Because `_do()` returns normally after these branches, `Executable.run()` treats the execution as successfully exhausted and does not run the generic exception persistence path.

Why this matters: the client sees an error SSE event, but refresh/history may not show a corresponding assistant failure message or recoverable state.

Proposed action: **localized cleanup.** Route every terminal `Event.error` through one helper that both yields the event and persists/updates the assistant message state with a consistent `error_type`, `error_message`, and status.

### P1 - Outbox coverage is good for completed tool/pre-tool writes, but enqueue failures still drop terminal state

The current outbox design is a strong boundary for writes that already have a logical payload: synchronous enqueue commits the intent (`framework/services/outbox_service.py:84-140`), the worker runs on startup (`app/lifespan.py:77-78`) and polls tenants (`app/lifespan.py:356-388`), pre-tool text/reasoning use outbox (`framework/agents/agent.py:1456-1488`), and tool completion uses outbox (`framework/agents/tool_executor.py:1241-1255`).

The remaining edge is explicit in the tool executor: if `enqueue_outbox()` itself raises, the code records a context error and continues, with the completion persistence lost (`framework/agents/tool_executor.py:1256-1270`). That is a reasonable availability tradeoff, but production readiness should make the resulting DB state detectable.

Proposed action: **localized cleanup.** Add a periodic/endpoint-visible invariant check for stale `running` execution parts older than a threshold, grouped by tool/agent/root call. Optionally add a compensating transition to `failed_persistence_unknown` when enqueue fails and the original request row is still reachable.

### P2 - SSE error event shape is better, but two producers still exist

`create_sse_response()` now creates standardized wrapper errors with `type`, `call_id`, `content.error_message`, `content.error_type`, timestamp, and optional `root_call_id` (`framework/utils/sse.py:432-442`). `Executable.run()` also yields structured `EventType.ERROR` with similar but not identical metadata and executable details (`framework/models/executable.py:736-753`). This is much better than silent close, but clients still need to handle both raw wrapper-created dicts and normal `Event`-based errors.

Proposed action: **localized cleanup.** Keep the wire keys stable, but centralize error-event construction so endpoint/SSE wrapper errors and executable errors share the same content contract, metadata content type, root-call attribution, and terminal-state semantics.

## Structural Recommendation

Do not keep widening parallel paths in `app/endpoints/execution.py`, `framework/utils/sse.py`, `framework/agents/agent.py`, and `framework/streaming/artifact_middleware.py`. The production boundary should be a small runner/message-state primitive:

- `begin_assistant_message(conversation_id, root_call_id, request_part_id)` creates a durable assistant response record with `status="streaming"`.
- `append_delta(seq, content, content_type)` checkpoints visible text/reasoning/artifact markers idempotently, either directly or through a compact outbox handler.
- `complete(final_content, metrics, response_id)` marks final success.
- `fail_partial(error_type, error_message, retryable/recoverable)` preserves already-visible content and marks the turn recoverable.
- `cancel_partial(reason)` preserves already-visible content and differentiates user cancel vs transport disconnect.

This lets SSE be transport, not source of truth. The existing `persistence_outbox` remains useful for at-least-once application, but the unit being protected should be "message state transition" rather than scattered text/tool helper calls.

## Sign-off View

Structural sign-off required before external production: P0 partial assistant-response persistence/recovery and disconnect finalization.

Localized cleanup can proceed independently: artifact rescue wrapper around LLM-stream exceptions, terminal error persistence helper, stale-running execution watchdog, and unified error-event factory.

No huge test suites were run for this review; this was a code-path audit against the current tree.
