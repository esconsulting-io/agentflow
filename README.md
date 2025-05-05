# Success Agents

A powerful, refactored agent system that integrates OpenAI's GPT models with custom tools for enhanced functionality and task automation. Built with FastAPI and Vue.js.

## Overview

Success Agents is a full-stack application featuring an AI agent framework designed for modularity, robustness, and extensibility. The backend automatically discovers and executes tools and sub-agents, while the Vue.js frontend provides an interactive chat interface. This version incorporates significant architectural improvements for enhanced performance, maintainability, and developer experience.

## Key Features

-   **Modular AI Agent Framework**: Robust framework supporting multiple agents (master/sub-agent hierarchy) and a wide array of tools. Refactored for clear separation of concerns.
-   **Dependency Injection**: Core components like `LLMService`, `ToolManager`, and `CallTracker` are injected into agents, improving testability and flexibility.
-   **Component-Based Conversation Management**: `ConversationManager` orchestrates dedicated components (`HistoryManager`, `LLMProcessor`, `ToolExecutor`, `StreamingResultCollector`).
-   **Extensible Tool System**: Easily add new tools using the `@tool` decorator.
-   **Automatic Discovery & Registration**: Agents and tools are automatically discovered and registered at runtime via decorators and the bootstrap process. Uniqueness checks prevent conflicts.
-   **Dynamic Pydantic Schemas**: Tool argument schemas are dynamically generated from function signatures and docstrings using Pydantic V2.
-   **Advanced Streaming**: Non-blocking, concurrent execution of tools/sub-agents via `asyncio.create_task`. Real-time streaming of LLM content, tool starts, tool ends, sub-agent thoughts/tool calls, and errors using Server-Sent Events (SSE), processed concurrently by the `ConversationManager` and `StreamingResultCollector`.
-   **Robust Error Handling**: Custom exceptions (`FrameworkError`, `ToolError`), configurable tool retries (via `@tool` decorator using Tenacity), and explicit error reporting throughout the execution flow, including the streaming output.
-   **Detailed Execution Tracking**: `CallTracker` records the hierarchy and status (success/error, args, results) of agent runs, tool calls, and sub-agent calls, including retry attempts.
-   **Structured JSON Logging**: Centralized logger (`enhanced_logger.py`) outputs structured JSON logs with automatic context injection (`conversation_id`, `message_id`, `call_id`, etc.) using `contextvars`.
-   **Centralized Configuration**: Uses `pydantic-settings` for easy configuration via environment variables or `.env` files (`core/config.py`).
-   **Modern UI**: Responsive Vue.js frontend (`web-app/ChatInterface.vue`) with TypeScript, Tailwind CSS, handling SSE chunks, state management for nested calls/orphans, tool display, and error retries.

## Key Refactoring Changes

This version includes significant backend refactoring focused on:

1.  **Separation of Concerns**: `ConversationManager`'s responsibilities were split into dedicated classes (`HistoryManager`, `LLMProcessor`, `ToolExecutor`, `StreamingResultCollector`, `SubAgentStreamProcessor`) residing in `framework/conversation/` and `framework/`. This makes each component smaller, focused, and easier to test/maintain.
2.  **Dependency Injection**: `BaseAgent` now receives its core dependencies (`LLMService`, `ToolManager`, `CallTracker`) during initialization (managed by `bootstrap.py` and `config.py`), rather than creating them internally.
3.  **Improved Streaming & Concurrency**: `ToolExecutor` now uses `asyncio.create_task` to launch tool tasks non-blockingly, returning immediately. `ConversationManager` uses `StreamingResultCollector` to process the results queue concurrently with background task execution. `SubAgentStreamProcessor` handles forwarding sub-agent streams with correct context.
4.  **Standardized Error Handling**: Introduced specific exception classes (`error_handling.py`) and refined error propagation, especially for tool execution failures within `ConversationManager` and `BaseAgent`.
5.  **Enhanced Tracking & Context**: `CallTracker` provides more detailed hierarchical tracking. ID propagation (`parent_execution_id`, `execution_id`, `llm_tool_call_id`) was standardized and fixed. Context propagation via `SubAgentStreamProcessor` and `_create_execution_context` ensures correct parent/child linking.
6.  **Refined Registration & Decorators**: Decorators now handle more configuration (retry, examples) and schema generation. The bootstrap process robustly handles deferred registrations and DI.
7.  **Model & API Consistency**: Consolidated core data models in `framework/models.py` and cleaned up redundant definitions.

## Project Structure

```
├── agent-server/              # FastAPI backend server
│   ├── main.py                # FastAPI app, API endpoints, context setup
│   ├── framework/             # Core agent framework (Refactored)
│   │   ├── conversation/      # NEW: Conversation lifecycle components
│   │   │   ├── __init__.py
│   │   │   ├── conversation_manager.py # Orchestrator
│   │   │   ├── history_manager.py      # History state
│   │   │   ├── llm_processor.py        # LLM stream interaction
│   │   │   ├── tool_executor.py        # Tool *launching* & validation
│   │   │   ├── stream_processor.py     # NEW: Contains SubAgentStreamProcessor
│   │   │   └── streaming_result_collector.py # NEW: Tool result queue processing & aggregation
│   │   ├── __init__.py
│   │   ├── base_agent.py      # Base agent class (uses DI)
│   │   ├── base_tool.py       # Base tool class
│   │   ├── decorators.py      # @agent, @register_agent, @tool decorators
│   │   ├── llm_service.py     # LLMService protocol & implementation
│   │   ├── models.py          # Core Pydantic models
│   │   ├── openai_utils.py    # OpenAI specific utilities
│   │   ├── registry.py        # agent_registry, deferred_registrations
│   │   ├── enhanced_logger.py # Structured JSON logging
│   │   ├── call_tracker.py    # Execution hierarchy tracking
│   │   └── tool_manager.py    # Per-agent tool storage/retrieval
│   ├── core/                  # Core system components
│   │   ├── __init__.py
│   │   ├── bootstrap.py       # Dynamic loading, registration processing, DI setup
│   │   └── config.py          # Settings loading (pydantic-settings), singleton creation
│   ├── agents/                # Agent implementations (inheriting BaseAgent)
│   │   ├── __init__.py
│   │   └── ...
│   ├── tools/                 # Tool implementations (using @tool)
│   │   ├── __init__.py
│   │   └── ...
│   ├── error_handling.py      # Custom exception classes
│   ├── prompts.py             # Prompt templates
│   ├── tests/                 # Unit/integration tests
│   ├── requirements.txt       # Backend dependencies
│   └── ...
│
├── web-app/                   # Vue.js frontend
│   ├── src/                   # Source code (components, services, pages, etc.)
│   └── ...                    # Config files (package.json, vite.config.ts)
│
├── .env.example               # Example environment file
├── README.md                  # This file
├── potential_errors.md        # Tracking file from review session
└── ...                        # Other project files (.gitignore, etc.)
```

## Setup Instructions

*(Setup instructions remain largely the same as before - ensure Python/Node versions are specified)*

### Prerequisites

-   Python 3.11+ (Required for asyncio.ExceptionGroup and asyncio.TaskGroup)
-   Node.js 16+
-   OpenAI API key

### Backend Setup

1.  Clone repo, `cd success_agents/agent-server`.
2.  Create venv: `python -m venv venv && source venv/bin/activate` (or `venv\Scripts\activate` on Windows).
3.  Install deps: `pip install -r requirements.txt`.
4.  Create `.env` from `.env.example`, add `OPENAI_API_KEY`. Configure optional settings like `LOG_LEVEL`, `CALL_TRACKER_MAX_HISTORY`.
5.  Run server: `python main.py`. (Server runs on `http://localhost:8000`).

### Frontend Setup

1.  `cd ../web-app`.
2.  Install deps: `npm install`.
3.  Run dev server: `npm run dev`. (Frontend runs on `http://localhost:5173`).

## Creating Custom Tools

Tools are the building blocks agents use. The framework uses decorators for easy creation and registration.

### Tool Creation Process

1.  **Location**: Place tool functions in Python files within `agent-server/tools/` (or subdirectories with `__init__.py`).
2.  **Definition**: Define an `async` or synchronous function. Use clear type hints for all arguments and the return value. Write a detailed docstring explaining purpose, args, and return value (used for schema generation).
3.  **Decorator (`@tool`)**:
    *   Apply the `@tool(...)` decorator from `framework.decorators`.
    *   **`name`**: The name the LLM uses to call the tool (defaults to function name).
    *   **`description`**: A clear description for the LLM (defaults to first line of docstring).
    *   **`agent`**: (Optional) Specify the agent instance this tool belongs to (e.g., `agent=master_agent` imported from `core.config`). If omitted, the tool is registered globally during bootstrap and *might* be added to all agents (check `bootstrap.py` logic - currently adds to all if no target specified). Best practice is usually to specify the agent.
    *   **`tags`**: (Optional) List of strings for categorization.
    *   **`group`**: (Optional) String for grouping tools (e.g., "Salesforce").
    *   **`icon`**: (Optional) String identifier for a UI icon.
    *   **`retry_config`**: (Optional) An instance of `RetryConfig` (defined in `decorators.py`) to control retry behavior (e.g., `retry_config=RetryConfig(strategy=RetryStrategy.EXPONENTIAL_BACKOFF, max_retries=3)`).
    *   **`examples`**: (Optional) A list of `ToolExample` dictionaries (`{"input": {...}, "output": ...}`) to provide few-shot examples to the LLM.

4.  **Error Handling**: Tools should raise standard Python exceptions for errors (e.g., `ValueError`, `HTTPError`, custom exceptions). The `BaseAgent.call_tool` method will catch these, log them, track the error in `CallTracker`, and package them into a `ToolResponse` with `error` and `error_type` fields. Do *not* return `ToolError` instances directly from the tool function itself.

### Example Tool

```python
# File: agent-server/tools/utility_tools.py
from framework.decorators import tool, RetryConfig, RetryStrategy, ToolExample
from core.config import master_agent # Import the specific agent instance
import random
import asyncio

@tool(
    name="get_random_number",
    description="Generates a random integer within a specified range.",
    agent=master_agent, # Register this tool specifically for the master agent
    tags=["utility", "number"],
    group="General Utilities",
    retry_config=RetryConfig(strategy=RetryStrategy.SIMPLE, max_retries=2, retry_delay=0.5),
    examples=[
        ToolExample(input={"lower_bound": 1, "upper_bound": 10}, output={"random_number": 7}),
        ToolExample(input={"lower_bound": 100}, output={"random_number": 153}) # upper_bound defaults
    ]
)
async def get_random_number(lower_bound: int, upper_bound: int = 1000) -> dict[str, int]:
    """
    Generates a random integer between lower_bound (inclusive) and upper_bound (inclusive).

    Args:
        lower_bound: The minimum possible value (inclusive).
        upper_bound: The maximum possible value (inclusive). Defaults to 1000.

    Returns:
        A dictionary containing the generated random number under the key 'random_number'.
    """
    if lower_bound >= upper_bound:
        # Raise standard error for invalid input
        raise ValueError("lower_bound cannot be greater than or equal to upper_bound")

    # Simulate potential transient issue
    if random.random() < 0.3: # 30% chance of simulated failure
         print(f"Simulating failure for get_random_number({lower_bound}, {upper_bound})")
         raise ConnectionError("Simulated network flake")

    await asyncio.sleep(0.1) # Simulate some async work
    result = random.randint(lower_bound, upper_bound)
    return {"random_number": result}
```

## Creating Custom Agents

Agents orchestrate tool use to achieve goals. Inherit from `BaseAgent` and use decorators.

### Agent Creation Process

1.  **Location**: Create agent classes in Python files within `agent-server/agents/`.
2.  **Definition**: Define a class inheriting from `framework.base_agent.BaseAgent`.
3.  **Decorator (`@agent`)**:
    *   Apply `@agent(...)` decorator from `framework.decorators`.
    *   **`name`**: Unique name for the agent.
    *   **`description`**: (Optional) Description.
    *   **`system_prompt`**: (Optional) Custom system prompt override.
    *   **`llm_config`**: (Optional) Agent-specific LLM config (e.g., `{"model": "gpt-4o"}`).
    *   **`examples`**: (Optional) List of agent-level interaction examples.
    *   **`icon`**: (Optional) UI icon identifier.
4.  **Registration (`@register_agent`)**:
    *   If the agent is a *sub-agent*, apply the `@register_agent(master_agent)` decorator (importing `master_agent` from `core.config`) above the `@agent` decorator. This registers the sub-agent as a callable tool on the master agent during bootstrap.
5.  **Initialization (`__init__`)**:
    *   Define `__init__(self, **kwargs)`.
    *   Crucially, call `super().__init__(**kwargs)`. The `@agent` decorator passes configuration via `kwargs`, and the `bootstrap` process injects dependencies (`llm_service`, `tool_manager`, `call_tracker`) via `kwargs`.
    *   Inside `__init__` (after `super().__init__`), you can access injected dependencies like `self.tool_manager`, `self.llm_service`. Use `self.register_tool(imported_tool_function)` to register globally defined tools specifically to this agent instance.
6.  **Custom Tools (Optional)**: Define methods within the agent class and decorate them with `@tool()` (no arguments needed in decorator, it defaults to the method name and uses the agent instance it's part of). These are automatically registered to this agent.

### Example Sub-Agent

```python
# File: agent-server/agents/simple_responder_agent.py
from framework.decorators import agent, register_agent, tool
from framework.base_agent import BaseAgent
from framework.llm_service import LLMService # Type hint for injected service
from framework.tool_manager import ToolManager # Type hint
from framework.call_tracker import CallTracker # Type hint
from core.config import master_agent # Agent to register with
from typing import Dict

@register_agent(master_agent) # Register this as a tool on master_agent
@agent(
    name="SimpleResponderAgent",
    description="A simple agent that just responds to a message, optionally using a custom tool.",
    llm_config={"model": "gpt-4o-mini", "temperature": 0.1}
)
class SimpleResponderAgent(BaseAgent):
    def __init__(self, llm_service: LLMService, tool_manager: ToolManager, call_tracker: CallTracker, **kwargs):
        # Pass all kwargs to super, including name, llm_config etc. from @agent
        # and injected dependencies from bootstrap
        super().__init__(
             llm_service=llm_service,
             tool_manager=tool_manager,
             call_tracker=call_tracker,
             **kwargs
        )
        # Access injected dependencies if needed after super().__init__()
        # self.llm_service = llm_service
        # self.tool_manager = tool_manager
        # No specific tools to register externally in this example

    @tool() # Register this method as a tool for *

## API Endpoints

- `GET /tools`: List all available tools and their metadata
- `POST /agent`: Interact with the agent using a message, history, and optional tool selection. Supports streaming.

## Testing

The project includes a comprehensive test suite using `pytest`.

### Running Tests

1. Navigate to the `agent-server` directory.
2. Run the test script:

```bash
cd agent-server
python run_tests.py
```

Or run individual tests using pytest:

```bash
cd agent-server
python -m pytest -xvs test_framework.py::test_tool_decorator_captures_metadata
```

## Development

The project uses:

- **Backend**: FastAPI with async support, Pydantic
- **Frontend**: Vue.js with TypeScript, Tailwind CSS, and Vite
- **AI Integration**: OpenAI's Chat Completions API with function calling

## License

This software is proprietary and confidential. Unauthorized copying, transfer, or reproduction of the contents of this software, via any medium, is strictly prohibited. 