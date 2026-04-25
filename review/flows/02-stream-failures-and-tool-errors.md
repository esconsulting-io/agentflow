# Flow 02: streaming response interrupted by model timeout/exception and by tool error mid-stream

## Scenario

A streaming chat begins successfully, then either the model stream fails/times out after the SSE response has started, or the model emits tool calls and a foreground tool fails while the root stream is still open.

## Holistic assessment

The flow uses mostly right primitives: `Event.error` for terminal failures, `ExecutionContext` for shared cancellation/seq/metrics, and `ToolExecutor` for isolating tool failures from the root agent loop. The intended semantics are good: model-level failures should terminate the root execution, while tool failures should become tool-result messages so the LLM can recover or explain.

The weak spot is inconsistent error severity. Some error events are terminal root errors, while others are nested tool errors that may be followed by more assistant text. In non-verbose mode, tool errors are deliberately re-scoped onto the parent call id, making them visible but also visually similar to terminal root errors. The stream protocol would benefit from an explicit `fatal`/`recoverable` or `execution_status` field on error events.

## Code path: model timeout/exception

- The root stream is created by `chat_with_agent()` and handed to `create_sse_response()` at `app/endpoints/execution.py:728-785`.
- `Executable.run()` emits the root `start`, then iterates `Agent._do()` at `framework/models/executable.py:531-600`.
- `_do()` calls `_process_chat_turn()`, which delegates to `chat()` at `framework/agents/agent.py:1418-1430` and `framework/agents/agent.py:994-1010`.
- `chat()` opens the model stream with `asyncio.wait_for(self.llm_service.create_response(...), timeout=self._llm_timeout)` at `framework/agents/agent.py:730-741`. This only bounds stream creation, not every later chunk.
- The provider stream is consumed in `async for chunk in stream_generator` at `framework/agents/agent.py:767-922`.
- LiteLLM stream wrapping converts provider stream failures into `RuntimeError("Streaming failed for model ...")` at `framework/llm/litellm_service.py:1272-1312`.
- `_process_chat_turn()` converts `EventType.ERROR` from `chat()` into `RuntimeError`, but direct exceptions from `chat()` also bubble out (`framework/agents/agent.py:1069-1072`).
- `Executable.run()` catches generic exceptions, persists a generic root error segment, yields root `error`, clears stale response-chain state in `finally`, logs failed metrics, and returns (`framework/models/executable.py:686-759`, `framework/models/executable.py:824-890`).
- SSE serializes the error event if it is yielded; otherwise its own catch-all emits a standardized error frame (`framework/utils/sse.py:432-442`).

## Code path: tool error mid-stream

- The first LLM turn may stream pre-tool text and then finish with tool calls. `chat()` accumulates tool-call deltas and yields a final dict delta containing `final_response`, `tool_calls`, reasoning, and thinking blocks (`framework/agents/agent.py:855-921`).
- `_process_chat_turn()` turns that final dict into a `ChatTurnResult` and stops the turn (`framework/agents/agent.py:1011-1056`).
- `_do()` persists pre-tool reasoning/text through the outbox, then calls `ToolExecutor.execute()` (`framework/agents/agent.py:1433-1505`).
- `ToolExecutor.execute()` appends the assistant message with `tool_calls` to LLM history before running tools (`framework/agents/tool_executor.py:347-358`).
- Each tool task resolves the tool/sub-agent, parses args, starts a `tool_request` or `sub_agent_request` part, and consumes the tool's own `run()` events (`framework/agents/tool_executor.py:660-805`, `framework/agents/tool_executor.py:995-1093`).
- If a tool raises, `_run_single_tool()` catches it, stores an error result for that `tool_call_id`, emits an `Event.error`, and later completes the execution part as failed (`framework/agents/tool_executor.py:1113-1157`, `framework/agents/tool_executor.py:1176-1255`).
- After all tool tasks complete, `ToolExecutor.execute()` appends a `role=tool` history message for each result, including errors (`framework/agents/tool_executor.py:458-494`).
- `_do()` continues the agent loop (`framework/agents/agent.py:1507-1513`), so the next LLM turn can see the tool error as tool output and produce a final response.

## State/data transitions

- Model failures before final response leave partial streamed deltas in the client and may have no final assistant text segment unless the generic root error segment is persisted by `Executable.run()` (`framework/models/executable.py:706-730`).
- Model failures clear `last_response_id` to avoid chaining off a broken turn (`framework/models/executable.py:824-831`).
- Tool failures are not root execution failures by default. They become `batch.tool_results[tool_call_id]` with `success=False` and an `error_message`/`error_type` payload (`framework/agents/tool_executor.py:1117-1135`).
- Tool completion persistence writes/updates execution request/response rows through the outbox with `status="failed"` and `error_info` (`framework/agents/tool_executor.py:1203-1255`).
- LLM history gets a matching tool-result message even for cancellations/incomplete tools, avoiding provider errors about missing tool outputs (`framework/agents/tool_executor.py:1158-1174`, `framework/agents/tool_executor.py:469-494`).

## Failure behavior

- Stream-opening timeout: the `wait_for()` in `chat()` raises `asyncio.TimeoutError`, which bubbles to `Executable.run()` and becomes a root error event (`framework/agents/agent.py:730-741`, `framework/models/executable.py:686-759`).
- Mid-stream provider exception: LiteLLM wraps it as `RuntimeError`, which becomes a root error event and failed metrics (`framework/llm/litellm_service.py:1310-1312`, `framework/models/executable.py:686-759`).
- SSE connection timeout: the SSE adapter emits a timeout error frame and cancels the root call (`framework/utils/sse.py:340-355`).
- Tool runner hang: `ToolExecutor` waits per event for `DEFAULT_TOOL_TIMEOUT + 30`, raises `TimeoutError`, records a failed tool result, and emits a tool error event (`framework/agents/tool_executor.py:995-1020`, `framework/agents/tool_executor.py:1113-1157`).
- Tool queue drain hang: `ToolExecutor.execute()` times out after `DEFAULT_TOOL_TIMEOUT + 60`, cancels pending tasks, drains trailing events, and still attempts to add available tool results to history (`framework/agents/tool_executor.py:396-447`).

## Issues found

1. **Model stream consumption has no per-chunk timeout in the agent path.** `Agent.chat()` times out only the creation of the stream generator (`framework/agents/agent.py:730-741`). If a provider opens the stream and then stalls forever without yielding or raising, the root stream can hang until the outer SSE connection timeout (`framework/utils/sse.py:340-355`). Tool/sub-agent runners have a per-event timeout (`framework/agents/tool_executor.py:995-1020`); model streams should have the same class of protection.

2. **Recoverable tool errors can look like terminal root errors when `verbose=false`.** `_run_single_tool()` re-scopes tool error events to the parent call id when the stream is not verbose (`framework/agents/tool_executor.py:1137-1156`). The agent may then continue and produce a final answer, but the client sees an `error` on the root call id before that. Without a recoverable/fatal marker, UI code can incorrectly stop rendering or mark the whole assistant turn failed.

3. **Partial root text before a model failure is not persisted as the partial content.** `Agent._do()` records final text only after a successful content turn (`framework/agents/agent.py:1580-1597`) and pre-tool text only once tool calls are found (`framework/agents/agent.py:1433-1488`). If the model emits text deltas and then the provider stream fails before yielding the final dict delta, `Executable.run()` persists only a generic error segment (`framework/models/executable.py:706-730`). The user saw partial content live, but refresh loses it.

4. **Root and nested error payloads are shaped differently.** `Executable.run()` yields a manual `Event` with JSON content and executable metadata (`framework/models/executable.py:741-758`), while `Event.error()` produces a simpler `{error_message, error_type}` payload (`framework/models/executable.py:355-370`). SSE can serialize both, but client behavior and timeline rendering have to tolerate multiple error schemas.

## Proposed fixes

- Add model-stream per-event timeout around `async for chunk in stream_generator` in `Agent.chat()`, probably using a helper shared with `ToolExecutor` so timeout semantics are uniform.
- Extend `Event.error()` or `EventMetadata.additional_data` with `fatal: bool` and `scope: "root" | "tool" | "sub_agent"`. For non-verbose tool errors, keep them visible but mark `fatal=false`.
- Track streamed root content in `Executable.run()` or `_process_chat_turn()` so a mid-stream model failure can persist a partial assistant segment with `status="failed"` plus the error metadata, instead of replacing it with only a generic error.
- Normalize error event construction through a single helper so root, tool, sub-agent, and SSE catch-all errors share stable keys.
