# Flow 03: long-running agent with multiple tool calls and a spawned sub-agent

## Scenario

A root agent receives a user message, needs several tool calls, delegates one task to a sub-agent, folds all tool/sub-agent results back into LLM history, and eventually streams a final answer.

## Holistic assessment

This flow is mostly structured around the right primitives. The strongest design choice is unifying tools and sub-agents in `ToolManager` and dispatching by `entry.role`, rather than maintaining separate registries. `ToolExecutor` is also the right place for concurrent execution, event multiplexing, DB execution rows, result caching, and LLM-history repair.

The remaining shape problem is that `ToolExecutor` has become a large orchestration hub for concurrency, persistence, non-blocking jobs, sub-agent history, approval visibility, result caching, metrics, and cancellation. The primitive is right, but it should be split along clear seams: foreground runner, non-blocking dispatcher, sub-agent setup, and execution-part persistence.

## Code path

- Root chat setup follows Flow 01 through `agent.run()` (`app/endpoints/execution.py:728-753`) and `Agent._do()` (`framework/agents/agent.py:1086-1792`).
- The agent builds stable tool definitions once for the run using `_resolve_selected_tool_definitions()` and passes them into each chat turn (`framework/agents/agent.py:1337-1356`).
- The LLM streams tool-call deltas; `Agent.chat()` buffers them via `_process_tool_call_deltas()` and emits final `tool_calls` in a dict delta (`framework/agents/agent.py:855-921`, `framework/agents/agent.py:924-957`).
- `_process_chat_turn()` converts the final dict delta into `ChatTurnResult.tool_calls` (`framework/agents/agent.py:1011-1056`).
- `_do()` persists any pre-tool text/reasoning, then calls `ToolExecutor.execute()` with all tool calls from the LLM turn (`framework/agents/agent.py:1433-1505`).
- `ToolExecutor.execute()` appends the assistant `tool_calls` message to LLM history before dispatching tools (`framework/agents/tool_executor.py:347-358`).
- Tool calls are scheduled immediately and throttled by `MAX_CONCURRENT_TOOLS`, defaulting to 10 from `AGENTFLOW_MAX_CONCURRENT_TOOLS` (`framework/agents/tool_executor.py:55-82`, `framework/agents/tool_executor.py:370-395`).
- Each `_run_single_tool()` resolves the entry from `tool_manager` and determines sub-agent vs tool by `tool_obj.role == ExecutionType.SUB_AGENT` (`framework/agents/tool_executor.py:674-680`).
- Foreground regular tools call `tool_obj.run(...)` with parent/root ids, conversation/message ids, context, and cancellation token (`framework/agents/tool_executor.py:955-992`).
- Foreground sub-agents record delegated query/history setup, then call `sub_agent.run(...)` with parent/root ids, scoped history, inherited context, model overrides, cancellation token, and incremented depth (`framework/agents/tool_executor.py:806-954`).
- Tool/sub-agent events are consumed, re-sequenced from the parent context, optionally forwarded to the client when `verbose=true`, and terminal result/error content is captured (`framework/agents/tool_executor.py:995-1093`).
- Results are stored in `batch.tool_results`, execution parts are completed through outbox, and LLM-facing tool result messages are appended in deterministic order (`framework/agents/tool_executor.py:1094-1255`, `framework/agents/tool_executor.py:458-494`).
- `_do()` continues the `while` loop after tools; the next LLM turn sees the assistant tool-call message plus one tool-result message per call (`framework/agents/agent.py:1379-1513`).

## State/data transitions

- A single `ExecutionContext` provides root call id, conversation id, message id, cancellation token, metrics collector, depth, and a monotonically increasing sequence counter (`framework/models/executable.py:107-184`).
- Tool request rows use the LLM tool-call id as the durable part id (`framework/agents/tool_executor.py:759-789`; `framework/services/execution_service.py:104-139`).
- Sub-agent request rows are `sub_agent_request` rather than `tool_request` through `request_part_type_for_kind()` (`framework/agents/tool_executor.py:763-770`).
- A sub-agent delegation also writes a scoped user/delegated query under the sub-agent call id (`framework/agents/tool_executor.py:813-842`).
- Prior sub-agent history is loaded for the same conversation/tool before the current sequence, then converted to scoped LLM history (`framework/agents/tool_executor.py:844-875`; `framework/agents/agent.py:599-642`).
- Child events originally have their own local seq; `ToolExecutor` replaces each event seq with `context.next_seq()` so the global timeline remains ordered (`framework/agents/tool_executor.py:1021-1026`).
- Regular tool return values are optionally cached/summarized before being added back to LLM history (`framework/agents/tool_executor.py:1094-1111`).
- Error/incomplete results still become tool-result history messages so the next LLM call satisfies provider tool-output invariants (`framework/agents/tool_executor.py:1158-1174`, `framework/agents/tool_executor.py:469-494`).

## Failure behavior

- Unknown or malformed tool calls become failed tool results and error events instead of crashing the root loop (`framework/agents/tool_executor.py:702-714`, `framework/agents/tool_executor.py:993-994`, `framework/agents/tool_executor.py:1113-1157`).
- Sub-agent recursion is bounded by `MAX_SUB_AGENT_DEPTH = 4` (`framework/agents/tool_executor.py:52`, `framework/agents/tool_executor.py:806-811`).
- Tool event waits have a per-event timeout (`framework/agents/tool_executor.py:995-1020`).
- Queue-drain timeout cancels outstanding tool tasks, waits up to 5 seconds, and drains trailing events (`framework/agents/tool_executor.py:396-447`).
- Cancellation propagates to regular tools and sub-agents through the shared cancellation token (`framework/agents/tool_executor.py:988`, `framework/agents/tool_executor.py:952`).
- Completion persistence failure is recorded in custom metrics and does not wedge the queue sentinel (`framework/agents/tool_executor.py:1245-1275`).

## Issues found

1. **Sub-agent execution passes raw JSON args as the sub-agent input, not the delegated query.** `delegated_query` is derived from `query`/`message`/`input` and persisted for history (`framework/agents/tool_executor.py:813-842`), but the actual `sub_agent.run()` input is `raw_args` (`framework/agents/tool_executor.py:933-954`). That means the sub-agent's current user message can be a JSON argument blob while the durable delegated query part is clean text. This can confuse sub-agent prompts and create a mismatch between what ran and what timeline/history says ran.

2. **Sub-agent start persistence is allowed to fail while the sub-agent still runs, which can orphan the response.** For sub-agents, `start_execution_part()` is deferred and awaited in a gather with delegated-query/history reads (`framework/agents/tool_executor.py:759-865`). If that start write fails, execution continues; later completion is gated by `execution_part_started` (`framework/agents/tool_executor.py:1231-1255`). The live stream can contain a sub-agent result with no durable request/response execution part.

3. **Long-running mixed tool batches have no explicit user-visible progress aggregate in non-verbose mode.** Nested start/delta/end events are suppressed unless `verbose=true` (`framework/models/executable.py:615-624`, `framework/agents/tool_executor.py:1084-1085`). For long foreground batches, the client may see no activity except occasional interaction/error events until the next assistant turn. The execution rows exist, but the stream lacks a compact parent-level progress signal.

4. **`ToolExecutor` is carrying too many responsibilities.** The same method handles throttling, queue draining, DB start/complete, sub-agent scoped history, background jobs, event rewriting, result caching, LLM-history mutation, and metrics (`framework/agents/tool_executor.py:281-523`, `framework/agents/tool_executor.py:660-1275`). This makes the long-running flow hard to reason about and increases regression risk when changing any one behavior.

## Proposed fixes

- Pass `delegated_query` rather than `raw_args` to `sub_agent.run()`, while still preserving raw args in `input_data`/metadata for auditability.
- Treat sub-agent request-row creation like regular foreground tool start: if the execution part cannot be created, either fail the sub-agent call before running or create a fallback durable error/status part. Do not allow a streamed child execution with no durable container.
- Emit parent-level progress events for non-verbose multi-tool batches, for example `delta` metadata with `content_type="tool_progress"` and counts `{started, completed, total}`. Keep nested detail gated by `verbose`.
- Split `ToolExecutor` into focused collaborators: `ExecutionPartRecorder`, `ForegroundToolRunner`, `SubAgentDelegationRunner`, and `NonBlockingDispatch`. Keep `ToolExecutor.execute()` as the coordinator so the external primitive remains stable.
