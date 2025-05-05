# Success Agents: End-to-End Request Trace

This document provides a detailed step-by-step trace of a sample user request flowing through the Success Agents system. It demonstrates the interaction between the client, the FastAPI backend (`agent-server`), the Master Agent, a Sub-Agent (`SalesforceAgent`), tool execution (including parallel calls, validation errors, and retries), and Server-Sent Events (SSE) streaming.

**Scenario:** User asks the main assistant (Master Agent): "Give me a summary of recent activity for client 'MegaCorp', including key opportunities and any recent news."

---

## 1. System Setup & Initialization

*(This happens once at server startup, orchestrated by `agent-server/core/bootstrap.py` and `agent-server/core/config.py`)*

1.  **Configuration Loading (`config.py`):** `pydantic-settings` loads configuration from `.env` (API keys, log levels, etc.). Singleton services are instantiated:
    *   `OpenAICompletionService` (as `llm_service`)
    *   `CallTracker` (as `call_tracker`)
    *   Master `ToolManager` (for `master_agent`)
    *   `MasterAgent` instance (`master_agent`), injected with `llm_service`, its `ToolManager`, and `call_tracker`.
2.  **Module Loading (`bootstrap.py`):** Dynamically imports Python modules from `agent-server/agents/` and `agent-server/tools/`. This triggers the execution of decorators within those files.
3.  **Decorator Processing (`decorators.py` -> `registry.py`):** Decorators gather metadata and store registration information temporarily in `framework.registry.deferred_registrations`:
    *   `@agent` on `MasterAgent`: Stores its config (name, description, system prompt, llm_config).
    *   `@agent` on `SalesforceAgent`: Stores its config.
    *   `@register_agent(master_agent)` on `SalesforceAgent`: Flags `SalesforceAgent` class to be registered as a tool on the `master_agent` instance later.
    *   `@tool` on `query_salesforce` function (in `tools/salesforce_tools.py`): Stores its metadata (name, description, parameters schema derived from signature/docstring, target agent=`SalesforceAgent`, retry config, examples).
    *   `@tool` on `get_conditional_info` function (in `tools/salesforce_tools.py`): Stores its metadata, target agent=`SalesforceAgent`.
    *   `@tool` on `web_search` function (in `tools/web_tools.py`): Stores its metadata, target agent=`MasterAgent`.
4.  **Deferred Registration Processing (`bootstrap.py`):**
    *   **Agents:** Iterates deferred agent registrations.
        *   Instantiates `SalesforceAgent`, injecting dependencies (`llm_service`, a *new* `ToolManager` instance for this agent, `call_tracker`) obtained from the central `config.py` singletons. Also passes agent config from the `@agent` decorator.
    *   **Tools:** Iterates deferred tool registrations.
        *   Creates `BaseTool` instance for `query_salesforce`. Calls `salesforce_agent_instance.register_tool(query_salesforce_tool)`.
        *   Creates `BaseTool` instance for `get_conditional_info`. Calls `salesforce_agent_instance.register_tool(get_conditional_info_tool)`.
        *   Creates `BaseTool` instance for `web_search`. Calls `master_agent.register_tool(web_search_tool)`.
    *   **Sub-Agent Registration:** Processes the `@register_agent` entry for `SalesforceAgent`.
        *   Creates a `BaseTool` instance that *wraps the `SalesforceAgent` instance*. This tool's `execute` method will essentially call the `SalesforceAgent.run` method.
        *   Calls `master_agent.register_tool(salesforce_agent_as_tool)`.
5.  **Server Ready (`main.py`):** FastAPI server starts, endpoints are available. The fully configured `master_agent` instance is ready to handle requests at `/agent`.

---

## 2. Client Request (User Interaction)

*(User types message in the Vue.js `web-app`)*

1.  **Frontend (`web-app/src/services/api.ts`):** Constructs an `AgentRequest` payload and sends an HTTP POST request to the backend `/agent` endpoint.

    **HTTP Request:**
    ```http
    POST /agent HTTP/1.1
    Host: localhost:8000
    Content-Type: application/json
    Accept: text/event-stream
    X-Conversation-ID: conv_123 # ID managed by client or generated

    {
      "message": "Give me a summary of recent activity for client 'MegaCorp', including key opportunities and any recent news.",
      "stream": true,
      "conversation_id": "conv_123",
      "history": [
        // ... potentially previous HistoryMessage objects ...
      ]
    }
    ```

---

## 3. Backend Request Handling (`agent-server/main.py`)

1.  **Endpoint Reception:** The `/agent` endpoint receives the POST request.
2.  **Context Setup:** Middleware generates a unique `message_id` (e.g., `msg_abc`). `conversation_id` (`conv_123`) is retrieved. These IDs are stored in `contextvars` for automatic logging via `enhanced_logger.py`.
3.  **Request Validation:** Request body is validated against the `framework.models.AgentRequest` Pydantic model.
4.  **Agent Selection:** The `master_agent` instance (from `config.py`) is selected.
5.  **Execution Start:** `main.py` calls `master_agent.run(request)`. This returns an async generator.
6.  **SSE Response:** A FastAPI `StreamingResponse` is created. It iterates over the async generator from `master_agent.run`, sending each yielded chunk as an SSE event to the client.

---

## 4. Master Agent Execution - Turn 1 (Delegate to Sub-Agent)

1.  **`BaseAgent.run` (Master):** Called with the validated `AgentRequest`. This method creates a `ConversationManager` instance (or uses an existing one if state needs to be preserved across `run` calls, depending on implementation) and calls its `run_streaming` method, passing the request details.
2.  **`ConversationManager.run_streaming` (Master):**
    *   Adds user message to `HistoryManager`.
    *   Calls `LLMProcessor.process_turn_streaming`.
    *   **Yields** LLM content chunks (if any) immediately.
    *   Receives `StreamingTurnResult` indicating `SalesforceAgent` tool call (`tc_master_01`).
    *   Appends assistant message (requesting tool) to `HistoryManager`.
    *   Calls `ToolExecutor.execute_tools_streaming` with the `SalesforceAgent` request.
3.  **`ToolExecutor.execute_tools_streaming` (Master):**
    *   Receives `SalesforceAgent` call request (`tc_master_01`).
    *   Validates args successfully.
    *   **Launches Task:** Creates background task for `_execute_single_tool_streaming(tool_name="SalesforceAgent", ...)` using `asyncio.create_task`.
    *   **Returns Immediately:** Returns the list `[salesforce_task]` and total attempted count `1` to `ConversationManager`.
4.  **`ConversationManager.run_streaming` (Master - Continues):**
    *   Receives `launched_tasks = [salesforce_task]` and `total_tool_calls_attempted = 1`.
    *   Calculates `expected_sentinels = 1`.
    *   **Starts Collector:** Initializes `StreamingResultCollector` with `expected_sentinels=1` and starts consuming the `chunk_queue` via `async for chunk in collector.run(): yield chunk`. *This runs concurrently with the background `salesforce_task`.*
5.  **`_execute_single_tool_streaming` (Master - Background Task):**
    *   Calls `master_agent.call_tool(tool_name="SalesforceAgent", ...)`.
6.  **`BaseAgent.call_tool` (Master calls Sub-Agent):**
    *   `CallTracker` starts (`execution_id="exec_sa_01"`).
    *   Identifies tool is a sub-agent (`SalesforceAgent`).
    *   Invokes `salesforce_agent_instance.run(stream=True, ...)` which returns an `AsyncGenerator`.
    *   Returns the `AsyncGenerator` and `execution_id="exec_sa_01"` back to `_execute_single_tool_streaming`.
7.  **`_execute_single_tool_streaming` (Master - Background Task Continues):**
    *   Receives the generator and `execution_id`.
    *   **Puts `tool_start`:** Puts the `TOOL_START` chunk for `SalesforceAgent` (`tc_master_01`, `execution_id="exec_sa_01"`) onto the `chunk_queue`.
    *   **`StreamingResultCollector` Consumes & Yields:** The collector loop (running in `ConversationManager`) gets the `TOOL_START` chunk from the queue.
    *   **SSE Chunk Sent:** `event: chunk\ndata: {"type": "TOOL_START", "data": {"tool_call_id": "tc_master_01", "name": "SalesforceAgent", ...}}\n\n`
    *   `_execute_single_tool_streaming` creates `SubAgentStreamProcessor` and `await processor.process_stream(generator)`. It now waits for the sub-agent stream to finish.

---

## 5. Sub-Agent Execution (`SalesforceAgent` instance)

1.  **`BaseAgent.run` (Sub-Agent):** Calls its `ConversationManager.run_streaming`.
2.  **`ConversationManager.run_streaming` (Sub-Agent):**
    *   Calls `LLMProcessor`. LLM requests `query_salesforce` (malformed `tc_sub_01`) and `query_salesforce` (correct `tc_sub_02`).
    *   Appends assistant message (requesting tools).
    *   Calls `ToolExecutor.execute_tools_streaming`.
3.  **`ToolExecutor.execute_tools_streaming` (Sub-Agent):**
    *   Validates args: `tc_sub_01` fails, `tc_sub_02` succeeds.
    *   **Handles Validation Error:** Puts `ERROR` chunk for `tc_sub_01` and a `None` sentinel onto the *sub-agent's* `chunk_queue`.
    *   **Launches Task:** Creates task for `_execute_single_tool_streaming(tool_name="query_salesforce", ...)` for `tc_sub_02`.
    *   Returns `[query_task]` and `total_attempted = 2`.
4.  **`ConversationManager.run_streaming` (Sub-Agent - Continues):**
    *   Receives `launched_tasks = [query_task]` and `total_tool_calls_attempted = 2`.
    *   Calculates `expected_sentinels = 2`.
    *   Starts its *own* `StreamingResultCollector` loop.
5.  **`_execute_single_tool_streaming` (Sub-Agent - Background Task `tc_sub_02`):**
    *   Calls `salesforce_agent.call_tool(tool_name="query_salesforce", ...)` for `tc_sub_02`.
6.  **`BaseAgent.call_tool` (Sub-Agent calls `query_salesforce`):**
    *   `CallTracker` starts (`exec_sf_tool_02a`).
    *   Executes the tool successfully. Gets result `[{'Id': 'opp_1', ...}]`.
    *   `CallTracker` ends (Success).
    *   Returns `ToolResponse` object containing the result and `execution_id="exec_sf_tool_02a"`.
7.  **`_execute_single_tool_streaming` (Sub-Agent - Background Task `tc_sub_02` Continues):**
    *   Receives `ToolResponse` for `tc_sub_02`.
    *   **Puts `tool_start`:** Puts `TOOL_START` chunk for `query_salesforce` (`tc_sub_02`, `exec_sf_tool_02a`) onto the *sub-agent's* `chunk_queue`.
    *   **Puts `tool_end`:** Puts `TOOL_END` chunk for `query_salesforce` (`tc_sub_02`, `exec_sf_tool_02a`) with result onto the *sub-agent's* `chunk_queue`.
    *   **Puts Sentinel:** Puts `None` onto the *sub-agent's* `chunk_queue`. Task finishes.
8.  **`StreamingResultCollector` (Sub-Agent):**
    *   Consumes `ERROR` chunk for `tc_sub_01`. **Yields** it.
    *   Consumes `None` sentinel (1/2).
    *   Consumes `TOOL_START` chunk for `tc_sub_02`. **Yields** it.
    *   Consumes `TOOL_END` chunk for `tc_sub_02`. **Yields** it. Stores result for history.
    *   Consumes `None` sentinel (2/2). Loop finishes.
9.  **`ConversationManager.run_streaming` (Sub-Agent - Continues):**
    *   Collector finishes successfully.
    *   **Awaits Background Task:** `await asyncio.gather([query_task])` completes.
    *   Appends tool results to sub-agent history.
    *   Loops to **Turn 2** (makes second LLM call with results).
    *   *(Trace continues similarly for subsequent tool calls within the sub-agent, yielding chunks via its collector)*
    *   Eventually, the sub-agent LLM generates its final text response.
    *   **Yields Final Content**: The sub-agent's `ConversationManager` yields final `CONTENT` chunks.
    *   Sub-agent `run_streaming` generator finishes.

*(Now, control flow bubbles back up)*

10. **`SubAgentStreamProcessor.process_stream` (Master - Forwarding):**
    *   The loop iterating the sub-agent's generator receives the chunks yielded by the sub-agent's `ConversationManager` (errors, tool starts, tool ends, content).
    *   For each chunk, it adds the correct context (`parent_execution_id="exec_sa_01"`, `sub_agent_name="SalesforceAgent"`) and **puts the re-contextualized chunk onto the *Master Agent's* `chunk_queue`**.
11. **`StreamingResultCollector` (Master - Still Running):**
    *   Concurrently consumes the re-contextualized chunks from the sub-agent forwarded by `SubAgentStreamProcessor`.
    *   **Yields Chunks:** Yields these chunks (nested tool starts/ends/errors, sub-agent content) out to the main `ConversationManager`.
    *   **SSE Chunks Sent:** These re-contextualized chunks are sent to the client.
12. **`_execute_single_tool_streaming` (Master - Background Task `tc_master_01`):**
    *   The `await processor.process_stream(generator)` call finally completes after the sub-agent finishes.
    *   It receives the final status (success).
    *   **Puts Final Chunk:** Puts the `TOOL_END` chunk for the *parent* `SalesforceAgent` tool call (`tc_master_01`, `execution_id="exec_sa_01"`) onto the *Master's* `chunk_queue`.
    *   **Puts Sentinel:** Puts `None` onto the *Master's* `chunk_queue`. Task finishes.

---

## 6. Master Agent Execution - Resuming Turn 1

1.  **`StreamingResultCollector` (Master):**
    *   Consumes the final `TOOL_END` chunk for `SalesforceAgent` (`tc_master_01`). **Yields** it. Stores result for history.
    *   **SSE Chunk Sent:** `event: chunk\ndata: {"type": "TOOL_END", "data": {"tool_call_id": "tc_master_01", ...}}\n\n`
    *   Consumes the `None` sentinel (1/1). Collector loop finishes.
2.  **`ConversationManager.run_streaming` (Master - Continues):**
    *   Collector finished successfully.
    *   **Awaits Background Task:** `await asyncio.gather([salesforce_task])` completes.
    *   Appends the `SalesforceAgent` result to master history.
    *   Loops to **Turn 2**.

---

## 7. Master Agent Execution - Turn 2 (Web Search)

*(Flow is similar to Turn 1 but simpler as `web_search` is a direct tool, not a sub-agent)*

1.  `ConversationManager` calls `LLMProcessor`. LLM requests `web_search` (`tc_master_02`).
2.  `ConversationManager` calls `ToolExecutor`.
3.  `ToolExecutor` validates args, launches background task for `web_search` using `asyncio.create_task`, returns `[web_search_task]` and count `1`.
4.  `ConversationManager` starts `StreamingResultCollector` expecting 1 sentinel.
5.  `_execute_single_tool_streaming` (Master - Background Task `tc_master_02`):
    *   Calls `master_agent.call_tool(web_search, ...)`.
    *   `BaseAgent.call_tool` runs, gets result (`ToolResponse`), execution_id `exec_ws_01a`.
    *   `_execute_single_tool_streaming` gets `ToolResponse`.
    *   Puts `TOOL_START` chunk onto master queue (`tc_master_02`, `exec_ws_01a`).
    *   Puts `TOOL_END` chunk onto master queue (`tc_master_02`, `exec_ws_01a`, result).
    *   Puts `None` sentinel onto master queue. Task finishes.
6.  `StreamingResultCollector` (Master):
    *   Consumes `TOOL_START`. **Yields** it -> **SSE Sent**.
    *   Consumes `TOOL_END`. **Yields** it. Stores result -> **SSE Sent**.
    *   Consumes `None` sentinel (1/1). Loop finishes.
7.  `ConversationManager` (Master):
    *   Collector finishes.
    *   Awaits background task: `await asyncio.gather([web_search_task])` completes.
    *   Appends `web_search` result to history.
    *   Loops to **Turn 3**.

---

## 8. Master Agent Execution - Turn 3 (Final Response)

1.  `ConversationManager` calls `LLMProcessor`.
2.  `LLMProcessor` gets final synthesized response from LLM stream.
3.  `LLMProcessor` yields `CONTENT` chunks -> `ConversationManager` yields them.
4.  **SSE Chunks Sent:** Final assistant message streams to client.
5.  LLM stream finishes. `StreamingTurnResult` indicates no tool calls.
6.  `ConversationManager` loop breaks (finish reason != "tool_calls").

---

## 9. Finalization and Response Completion

1.  Generator returned by `master_agent.run` finishes.
2.  FastAPI `StreamingResponse` closes the connection.
3.  Client has received all chunks and rendered the complete interaction.
