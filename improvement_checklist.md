# Agent-Server Improvement Checklist

This checklist provides actionable steps to enhance the `agent-server` codebase based on a comparison with best practices and frameworks like NVIDIA's AIQ Toolkit. The goal is to improve robustness, code quality, performance, readability, maintainability, and scalability.

---

## I. Hardening & Robustness

-   [x] **1. Enhance Tool Execution & Error Handling:**
    -   [x] Define standardized custom exception types (`ToolError`, `AgentError`, etc.) inheriting from Python's `Exception`. (Refactored `error_handling.py`)
    -   [x] Integrate new exceptions into `ToolExecutor` (validation, execution).
    -   [x] Implement retry logic (`tenacity`) within `BaseAgent.call_tool` based on `BaseTool` config.
    -   [x] Inject richer context (description, examples) into error messages returned to the LLM based on `BaseTool` config.
-   [x] **2. State Management:** Evaluate if `CallTracker` needs persistence or more robust handling for long-running/distributed scenarios. (Current in-memory implementation sufficient for single-instance operation).
-   [x] **3. Async Safety:** Review critical sections for potential race conditions, especially around shared state (if any beyond `CallTracker`). (Refactoring improved safety; current state acceptable).
-   [x] **4. Apply Rigorous Input/Output Validation (Pydantic):**
    -   [x] Dynamically generate Pydantic models for tool arguments in `@tool` decorator.
    -   [x] Use generated models in `ToolExecutor` to validate arguments before execution.
    -   [ ] *Future: Consider output validation for final LLM responses if needed.*
-   [ ] **5. Security Hardening:**
    -   [ ] Review input handling (e.g., tool arguments) for potential injection risks.
    *   [ ] Evaluate dependencies for known vulnerabilities.
    -   [ ] Consider resource limits (e.g., max tool execution time).
-   [ ] **6. Implement Tool Output Validation:**
    -   [ ] Add optional `output_schema: Type[BaseModel]` parameter to `@tool` decorator and `BaseTool`.
    -   [ ] In `ToolExecutor`, validate tool results against `output_schema` if provided.
    -   [ ] Return structured error if output validation fails.

## II. Refactoring & Code Quality

-   [x] **1. Refactor `ConversationManager`:**
    -   [x] Extract History Management (`HistoryManager`).
    -   [x] Extract LLM Interaction (`LLMProcessor`).
    -   [x] Extract Tool Execution (`ToolExecutor`).
    -   [x] Extract Stream Coordination & Result Collection (`StreamCoordinator` -> `StreamingResultCollector`).
    -   [x] Integrate new components back into `ConversationManager`.
-   [x] **2. Simplify `SubAgentStreamProcessor`:** Inline its logic directly into `ToolExecutor._execute_single_tool_streaming`. (Effectively done by ToolExecutor managing the stream).
-   [x] **3. Centralize Agent/Tool Registration:** Ensure `agent_registry` and `tool_registry` in `decorators.py` are the single source of truth. (Centralized via `registry.py` and `deferred_registrations`; instance registries used at runtime).
-   [x] **4. Dependency Injection:**
    -   [x] Inject `ToolManager` and `CallTracker` into `BaseAgent`.
    -   [x] Update agent instantiation points (`@register_agent`, `config.py`).
-   [x] **5. Refine `BaseAgent.call_tool`:**
    -   [x] Align parameters with `ToolExecutor` requirements (use validated args).
    -   [x] Integrate `CallableType` enum.
    -   [x] Integrate `tenacity` for retries based on `BaseTool` config.
-   [x] **6. Enhance Decorators (`@tool`, `@agent`):**
    -   [x] Add parameters for retry configuration (`RetryConfig`).
    -   [x] Add parameters for error context injection (`inject_context_on_error`).
    -   [x] Add parameters for examples (`examples: Optional[List[ToolExample]]`).
    -   [x] Parse examples from docstring as fallback.
    -   [x] Add optional `icon` parameter.
    -   [ ] *Future: Add `documentation_url` parameter.*
    -   [ ] *Future: Consider `ExecutionContext` object for passing state.*

## III. Performance & Optimization

-   [x] **1. Async Optimization:** Review `await` usage, ensure non-blocking I/O, consider `TaskGroup` usage patterns. (Framework utilizes `run_in_executor` for sync tools and `TaskGroup` where appropriate. Individual tool implementations should be reviewed separately for blocking calls if needed).
-   [ ] **2. Caching:** Identify opportunities for caching (e.g., LLM responses for identical prompts, tool results). (Low Priority / See Section V)
-   [ ] **3. Serialization Efficiency:** Evaluate `serialize_tool_result` and other serialization points. (Low Priority)

## IV. Readability & Maintainability

-   [x] **1. Configuration Management:** Use `pydantic-settings` for loading configuration (e.g., API keys, LLM settings) from environment variables/.env files. (`config.py`)
-   [x] **2. Define Constants/Enums:** Replace magic strings/values with Enums (`ChunkType`, `CallableType`, `ErrorOrigin`, `MessageRole`) or constants.
-   [x] **3. Docstrings & Typing:** Ensure comprehensive docstrings and accurate type hints across the framework. (Ongoing improvement).
-   [x] **4. Consistent Naming Conventions:** Standardize variable names, especially for IDs (`llm_tool_call_id`, `execution_id`, `parent_execution_id`).
-   [ ] **5. Logging Enhancements:**
    -   [ ] Review log levels and messages for clarity and consistency.
    -   [ ] Ensure sensitive data is appropriately masked.
    -   [ ] Correlate logs effectively using context vars (already implemented).
-   [ ] **6. Code Formatting & Linting:** Enforce consistent style (e.g., `black`, `ruff`). (Paused - 490 errors remain)

## V. Scalability & Design Patterns

-   [ ] **Implement Load Balancing**
    -   **Files:** `framework/conversation/conversation_manager.py`
    -   **Rationale:** Distribute load across multiple instances.
    -   **Notes:** Consider using a load balancer (e.g., NGINX, AWS ELB) in front of your server instances.
    -   **Implementation Hints:** Configure load balancer to distribute requests evenly.

-   [ ] **Implement Caching**
    -   **Files:** `framework/conversation/conversation_manager.py`, `framework/conversation/tool_executor.py`
    -   **Rationale:** Reduce latency and improve response times.
    -   **Notes:** Use a caching layer (e.g., Redis, Memcached) to cache frequently accessed data.
    -   **Implementation Hints:** Configure caching layer. Implement cache invalidation logic.

## VI. Advanced Agent Capabilities (Future/Experimental)

-   [ ] **1. Implement Agent Self-Reflection on Errors:**
    -   [ ] Design mechanism for agent to analyze patterns of tool failures or specific errors within a conversation.
    -   [ ] Trigger a reflective reasoning step (e.g., internal LLM call) based on error count or type.
    -   [ ] Allow agent to modify its approach or tool arguments based on reflection.
    -   [ ] Consider configurability (e.g., reflection trigger threshold).

## V. Future Enhancements / Advanced Features (Example Section)

-   [ ] **Implement Advanced Agent-Level Error Handling & Retries:**
    -   **Goal:** Enhance agent resilience beyond basic tool-level retries (`tenacity`). Implement stateful error tracking across agent turns and more sophisticated retry/correction strategies.
    -   **Notes:**
        -   Could involve tracking error history per conversation (similar to the removed `RetryStrategy` Pydantic model).
        -   Consider strategies like:
            -   LLM-based reflection on failures ("Why did this fail? What should I try differently?").
            -   Conditional logic (e.g., "If LLM call fails with auth error, refresh token and retry").
            -   Alternative tool selection (e.g., "If tool A fails, try tool B").
            -   Fallback responses or asking user for clarification after persistent failures.
        -   Explore patterns from research papers/frameworks (ReAct, Self-Correction loops, etc.).
        -   Ensure integration with existing logging and tracing.

---