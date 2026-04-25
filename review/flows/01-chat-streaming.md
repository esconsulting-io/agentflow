# Flow 01: first/user chat -> streaming agent response happy path

## Scenario

A user sends a first or normal chat message to `POST /api/v1/agent/{id}/chat` with `stream=true`. The API should create or reuse a conversation, persist the user turn, start a root agent execution, stream assistant deltas over SSE, persist the assistant answer, update metrics/response-chain state, and release request/SSE resources.

## Holistic assessment

The flow is structured around the right high-level primitive: a root `Executable.run()` that yields typed `Event` objects and a single SSE adapter that serializes those events. That is the correct center of gravity for streaming because the same lifecycle model covers agents, tools, and sub-agents.

The main shape issue is that the HTTP handler still owns too many orchestration responsibilities before the primitive starts: dedup locking, conversation creation, history rebuild, attachment fetch, KB/entity/memory enrichment, context block snapshots, request context, user-message persistence, title/memory scheduling, and SSE slot handling all live in `app/endpoints/execution.py`. The primitive is good; the endpoint should likely be reshaped into a thin adapter over a `ChatTurnService` that returns `{event_generator, release_hooks, created_conversation}`.

## Code path

- Router registration: `app/endpoints/execution.py:97` defines prefix `/agent`; `app/asgi.py:279` includes the router under `/api/v1`, so the path is `/api/v1/agent/{id}/chat`.
- Entry: `chat_with_agent()` starts at `app/endpoints/execution.py:405`.
- Request idempotency: `extract_client_ids()` plus `try_acquire_request_lock()` run before expensive work at `app/endpoints/execution.py:424-443`.
- Auth/request setup: `_init_authenticated_request()` loads user settings and agent in parallel at `app/endpoints/execution.py:445-449` and `app/endpoints/execution.py:136-145`.
- Pre-LLM setup: conversation ensure/history rebuild, attachments, context refs, KB search, prompt blocks, archival recall, user profile, and prompt configs run through `asyncio.gather()` at `app/endpoints/execution.py:623-651`.
- Input enrichment: KB/entity/file/archive context is packed into `llm_input`, then multimodal-compatible `agent_input` is built at `app/endpoints/execution.py:668-697`.
- Persistence seed: `_reserve_seq_and_persist_user_message()` reserves a sequence block and writes the raw user message at `app/endpoints/execution.py:716-725` and `app/endpoints/execution.py:204-240`.
- Root execution: `agent.run(...)` is created with a generated call id, conversation id, message id, history, seq, request context, model overrides, and response-chain preload at `app/endpoints/execution.py:728-753`.
- SSE: the handler acquires an SSE slot and returns `create_sse_response()` around the generator at `app/endpoints/execution.py:756-785`; `framework/utils/sse.py:254-458` handles serialization, timeout, disconnect cancellation, and slot release.
- Lifecycle wrapper: `Executable.run()` creates `ExecutionContext`, emits root `start`, filters/aggregates events, catches errors/cancellation, records metrics, and emits root `end` at `framework/models/executable.py:442-927`.
- Agent loop: `Agent._do()` prepares context/history, appends the user message to LLM history, manages memory, builds stable system/tool definitions, then iterates turns at `framework/agents/agent.py:1086-1792`.
- LLM streaming: `Agent.chat()` calls `LiteLLMService.create_response(..., stream=True)` under a timeout for stream opening at `framework/agents/agent.py:712-741`, consumes chunks at `framework/agents/agent.py:767-922`, emits text/reasoning deltas, and records response-chain metadata at `framework/agents/agent.py:905-921`.
- Final persistence: when the turn has content and no tool calls, `_do()` records reasoning/text segments and appends the assistant message to in-memory history at `framework/agents/agent.py:1576-1609`.

## State/data transitions

- Client ids become the request-dedup key and durable `conversation_id`/`message_id`.
- Conversation metadata is created with `auto_created`, `first_message_at`, source, optional page id, and agent config before history rebuild (`app/endpoints/execution.py:515-531`).
- Existing conversations rebuild canonical LLM history from `conversation_parts`; first-turn conversations start with empty history (`app/endpoints/execution.py:541-572`).
- User-visible context is not persisted as the raw message. The raw user message is persisted with `enrichment_data` and `turn_input`, while enriched context is sent to the model as `agent_input` (`app/endpoints/execution.py:697-725`).
- Sequence ownership starts with `ConversationService.reserve_seq_block()` for the user part, then `ExecutionContext.initial_seq` continues event/part sequencing from there (`app/endpoints/execution.py:219-240`, `framework/models/executable.py:167-184`).
- SSE frames are encoded from `Event` objects after requiring a non-null `seq` (`framework/utils/sse.py:356-394`).
- The assistant answer is streamed as many `delta` events, then persisted once as a text segment after the model turn is accepted (`framework/agents/agent.py:779-832`, `framework/agents/agent.py:1590-1597`).
- On success, `ExecutionService.log_execution_metrics()` is called from `_do()` (`framework/agents/agent.py:1740-1760`) and `Executable.run()` emits final root `end` with aggregated deltas/metrics (`framework/models/executable.py:892-926`).

## Failure behavior

- Pre-handoff endpoint failures release the request lock and may persist a generic assistant error if the conversation id was already persisted (`app/endpoints/execution.py:810-840`).
- SSE capacity failure returns `503` before handoff (`app/endpoints/execution.py:756-758`).
- Client disconnect triggers cancellation through `cancel_call(last_root_call_id)` and closes the generator (`framework/utils/sse.py:405-431`).
- If the root generator raises after handoff, `Executable.run()` generally converts it into an `error` event and returns (`framework/models/executable.py:686-759`); the SSE layer also has a final catch-all that serializes uncaught exceptions (`framework/utils/sse.py:432-442`).
- Empty LLM responses retry twice, then emit `LLMEmptyResponseError` and log failed metrics (`framework/agents/agent.py:1612-1663`).

## Issues found

1. **User-message persistence is best-effort even though the comment says it is guaranteed.** `_reserve_seq_and_persist_user_message()` catches all exceptions from `_persist_user_message()` and continues the agent run (`app/endpoints/execution.py:221-239`). The docstring says the DB write is awaited "to guarantee the message is persisted before the agent starts processing" (`app/endpoints/execution.py:214-218`), but a first-turn stream can succeed with no durable user row. That breaks refresh/timeline reconstruction and makes the assistant segment look ungrounded.

2. **Endpoint and execution wrapper can persist duplicate generic error assistant segments in different failure windows.** The endpoint persists errors before handoff (`app/endpoints/execution.py:819-840`) and `Executable.run()` persists root agent errors after handoff (`framework/models/executable.py:706-730`). The `_execution_handed_off` flag prevents endpoint duplication only after returning the SSE response, but errors during early generator consumption are owned by `Executable.run()` while errors before generator handoff are owned by the endpoint. This is workable, but it is not a single error-recording contract and will be easy to regress.

3. **The endpoint is too broad for a production streaming boundary.** `chat_with_agent()` spans request admission through context assembly and stream handoff (`app/endpoints/execution.py:405-840`). Because resource-release behavior, persistence, and request shaping are interleaved, the happy path is harder to validate than the `Executable` primitive itself.

## Proposed fixes

- Make user-message persistence a hard precondition for chat, or explicitly mark the conversation with a failed user-persistence status and stop. If availability concerns require best-effort mode, persist a synthetic system/error part and return an SSE error before starting the LLM.
- Move first/user chat orchestration into a service such as `ChatTurnService.prepare_stream()` that owns conversation creation, history/context preparation, user-part persistence, runtime kwargs, and handoff hooks. Keep `chat_with_agent()` as auth/request/response glue.
- Centralize root error persistence around execution lifecycle instead of splitting it between endpoint and `Executable.run()`. The endpoint should handle only failures before an execution context exists; once `agent.run()` is constructed, root lifecycle persistence should be the source of truth.
