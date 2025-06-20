# 🏗️ System Architecture Overview

A comprehensive guide to the unified agent framework architecture, centered around **Backend-Driven Rendering**.

## 🎯 **System Overview**

This system provides a **real-time streaming agent framework** featuring a universal rendering engine driven by rich metadata from the backend. The architecture is designed for maximum extensibility and clean separation of concerns.

## 🔄 **Recent Major Achievement: Tool Call Data Format Standardization**

### ✅ **Completed: Universal Tool Call Format with Intelligent Sub-Agent Detection**

We have achieved true single-format architecture for tool calls throughout the entire system:

#### **Breakthrough: OpenAI Format Everywhere**
- **Single Universal Format**: Extended OpenAI tool call format used throughout entire codebase
- **Zero Conversion Layers**: Eliminated all format conversion functions and complex classes
- **API Compatibility**: Extra fields safely ignored by OpenAI API - no cleaning needed
- **Dramatic Simplification**: Reduced tool call related code by ~80%

#### **Format Structure**
```json
{
  "id": "call_123",
  "type": "function", 
  "function": {
    "name": "tool_name",
    "arguments": "{\"param\": \"value\"}"
  },
  "_context": {
    "tool_type": "sub_agent",
    "execution_context": {...},
    "stream_handler": {...}
  }
}
```

#### **Intelligent Sub-Agent Detection**
- **Automatic Detection**: System automatically detects sub-agents via `CallType.SUB_AGENT` inspection
- **Agent-Aware Enrichment**: Uses agent's tool manager for accurate detection
- **Graceful Fallback**: Falls back to global registry if agent context unavailable
- **Zero Configuration**: No manual sub-agent marking required

#### **Key Functions**
- **`enrich_tool_calls()`**: Single utility function that adds `_context` fields
- **`_detect_tool_type()`**: Intelligent sub-agent detection via callable_type inspection
- **Tool Execution**: ToolExecutor works directly with enriched OpenAI format

#### **Benefits Achieved**
- ✅ **Architectural Purity**: Single format eliminates complexity
- ✅ **Testing Simplicity**: Plain dictionaries throughout - no hybrid objects
- ✅ **Performance**: Zero conversion overhead
- ✅ **Maintainability**: One format to understand and debug
- ✅ **Intelligence**: Automatic sub-agent detection without configuration
- ✅ **Future-Proof**: OpenAI compatibility ensures longevity

#### **Tool Call Data Flow (Simplified)**
```
LLM Response (OpenAI format)
    ↓
enrich_tool_calls() (add _context)
    ↓
ToolExecutor (uses OpenAI format directly)
    ↓
Frontend (helper functions extract data)
    ↓
OpenAI API (ignores extra _context fields)
```

**No conversion layers, no complex classes, just enriched OpenAI format throughout.**

### ✅ **Completed: Simplified Agent API**

We have achieved a dramatically simplified API that makes agent development intuitive and consistent:

#### **Core Design Principles**
- **Agents are Agents**: No conversion to workflows or tools - agents stay agents
- **Tools are Tools**: Deterministic functions without LLMs
- **Consistent Chaining**: Both agents and tools support the same chaining pattern
- **No Extra Classes**: Extended existing BaseAgent and BaseTool instead of creating new ones

#### **Simplified API Examples**
```python
# Agent chaining - configure with steps
pipeline = agent.plan().call("analyze").reason().reflect()

# Run the configured agent (always async, always streams)
async for chunk in pipeline.run(message, conversation_id, message_id):
    # Process streaming chunks

# Tool chaining - same pattern!
tool = BaseTool(func=processor, name="processor", description="Process data")
tool.call("validate").call("transform").call("save")

# Sub-agent registration uses existing patterns
parent.register_agent(ResearchAgent())
```

#### **Key Simplifications**
- **No Workflow Concept**: Chaining just configures the agent with steps
- **No Dual-Mode Methods**: Direct execution uses `_call()`, chaining uses descriptive names
- **No as_tool()**: Agents remain agents, registered as sub-agents
- **Single run() Method**: Always async, always streams
- **Reused Patterns**: Sub-agent registration uses existing decorator system

#### **Implementation Details**
- **BaseAgent**: Added `_workflow_steps` for chained operations
- **BaseTool**: Added `_steps` for tool chaining
- **Chaining Methods**: Return `self` for fluent API
- **Execution**: `run()` and `execute()` check for steps and run them

#### **Benefits Achieved**
- ✅ **Intuitive API**: Natural chaining feels right
- ✅ **Consistent Design**: Agents and tools work the same way
- ✅ **Less Code**: No extra classes or concepts
- ✅ **Clear Mental Model**: Agents have LLMs, tools are deterministic

### ✅ **Completed: Capability Tool Result Standardization**

We have standardized all capability tools to use the `ToolResponse` pattern for maximum resilience and consistency:

#### **Problem Solved**
- **Before**: BaseAgent was hardcoding field names like `"reasoning_steps"`, `"adequate"`, `"plan_steps"`, `"documents"`
- **Before**: Tools were yielding raw dictionaries instead of standardized responses
- **Before**: Tight coupling between BaseAgent and individual tool implementations

#### **Standardized Pattern**
All capability tools now follow the consistent pattern:
1. **During Execution**: Yield `ToolProgress` chunks for streaming updates
2. **Final Result**: Yield `ToolResponse` object with standardized structure

```python
# Tools yield progress during work
yield ToolProgress.start("phase_name", "Starting work...")
yield ToolProgress.update("phase_name", "Making progress...")

# Tools end with standardized response
yield ToolResponse(
    name="tool_name",
    result={"key": "value"},  # Tool-specific data structure
    call_id=tool_call_id
)
```

#### **BaseAgent Detection Pattern**
```python
# Generic detection - no hardcoded field names
async for chunk in capability_tool(...):
    if isinstance(chunk, ToolResponse):
        result = chunk.result  # Access tool result generically
        break
    else:
        yield chunk  # Stream progress chunks
```

#### **Standardized Tools**
- ✅ **Planning**: `ToolResponse(name="planning", result={"requires_plan": bool, "plan_steps": []})`
- ✅ **Reasoning**: `ToolResponse(name="reasoning", result={"reasoning_steps": [], "conclusions": ""})`
- ✅ **Reflection**: `ToolResponse(name="reflection", result={"adequate": bool, "critique": ""})`
- ✅ **Retrieval**: `ToolResponse(name="retrieval", result={"documents": [], "total_found": int})`

#### **Benefits Achieved**
- ✅ **Resilient**: No hardcoded field detection - works with any tool result structure
- ✅ **Extensible**: New capability tools can be added without BaseAgent changes
- ✅ **Consistent**: All tools follow same `ToolProgress` → `ToolResponse` pattern
- ✅ **Clean Architecture**: Clear separation between tool implementation and BaseAgent orchestration
- ✅ **Error Handling**: Tools handle their own errors; BaseAgent relies on tool's proper error handling

#### **Tool Result Flow**
```
Capability Tool → ToolProgress (streaming) → ToolResponse (final) → BaseAgent (generic handling)
```

**Universal pattern eliminates tool-specific coupling and hardcoded field dependencies.**

### ✅ **Previous Achievement: Knowledge System & Frontend Standardization**

We have successfully standardized the knowledge system and frontend to use unified tool progress:

#### **Knowledge System Changes**
- **Standardized Progress Format**: All knowledge operations now use `ToolProgressChunk` instead of legacy `StreamChunk`
- **Simplified KnowledgeManager**: Now returns documents directly (no streaming) for easier integration
- **Unified Knowledge Tools**: `knowledge_search` tool with 4-phase progress tracking:
  1. KB Discovery - Finding available knowledge bases
  2. Multi-KB Search - Searching multiple knowledge bases
  3. Result Processing - Processing and ranking results  
  4. Search Complete - Final results with metadata

#### **Frontend Simplification**
- **Removed Legacy Components**: Deleted old capability-specific displays (PlanningDisplay, ReasoningDisplay, ReflectionDisplay)
- **Unified Progress System**: All progress now uses `ToolProgressDisplay` component
- **Cleaned Component Registry**: Simplified `GenericComponentRegistry` to handle legacy types gracefully
- **Removed Old States**: Eliminated `thinkingState`, `plannerState`, `reflectionState`, `knowledgeState`
- **Single Processing Path**: `useUnifiedStream` handles all chunk types consistently

#### **Benefits Achieved**
- ✅ **Consistent Progress Format**: Everything uses `ToolProgressChunk` with `stage_progress` type
- ✅ **Simplified Codebase**: Removed 500+ lines of legacy capability-specific code
- ✅ **Better Performance**: Single processing path for all progress updates
- ✅ **Easier Maintenance**: One progress display system to maintain
- ✅ **Consistent UX**: Unified progress indicators across all features

#### **Tool Progress Flow**
```
Backend Tool → ToolProgress.start/update/complete → stage_progress chunks → Frontend ToolProgressDisplay
```

All tools (including knowledge search and capability tools) now emit standardized `stage_progress` chunks that are processed by the unified frontend system.

**Primary Flow**

## Initialization

Prepare context, history, config overrides, and set up the main loop (while llm_turn <= MAX_TURNS).
Set llm_turn = 1, reflection_attempt = 0.

## Main Loop (per turn):

### a. Automatic Retrieval Phase (if enabled - before conversation starts)
If `enable_retrieval` is True and this is the first turn:
- Run automatic `retrieval(...)` capability tool with the user query.
- Yield all retrieval (knowledge) chunks.
- Add the retrieved knowledge (as a system message) to the conversation history.

### b. Automatic Planning Phase (if enabled - before first LLM turn)
If `enable_planning` is True and this is the first turn:
- Run automatic `planning(...)` capability tool with the user query and current history.
- Yield all planning chunks.
- If planning produces a plan, add it to the conversation history.

### c. LLM Turn
- Call the LLM (via `await self._process_llm_turn(...)`).
- Get back a result dict: `{content, tool_calls, finish_reason}`.
- Add the LLM's message to the conversation history.

### d. Tool Execution (if tool calls present)
If tool calls are present:
- Add the assistant message with tool calls to the conversation history.
- Group tool calls: If multiple tools are called, execute them concurrently (using `ToolExecutor.execute_tools_concurrently`).
- Yield tool execution chunks as they arrive.
- Add tool results to the conversation history.
- **Automatic Reasoning Phase (if enabled):**
  - If `enable_reasoning` is True, run automatic `reasoning(...)` capability tool after tool execution.
  - Yield reasoning chunks.
  - Add reasoning output to the conversation history.
- Increment `llm_turn += 1` and continue to the next loop iteration.

### e. Direct Response (if finish_reason == "stop")
- Emit the final response and yield its chunks.
- **Automatic Reflection Phase (if enabled):**
  - If `enable_reflection` is True, run automatic `reflection(...)` capability tool.
  - Yield reflection chunks.
  - Increment `reflection_attempt += 1`.
  - If reflection suggests improvement and max attempts not reached:
    - Add the critique/refinement feedback to the conversation history.
    - Increment `llm_turn += 1` and continue the loop (refinement workflow).
  - If reflection is satisfied or max attempts reached, end the loop and return.

### f. End Condition
If neither tool calls nor a direct response, or if max turns/reflections are exceeded, break the loop.

**🚀 Key Architectural Pillars:**
- ✅ **Backend-Driven Rendering**: The backend dictates UI component selection and configuration via a `DisplayConfig` object.
- ✅ **Universal Chunk System**: A highly efficient streaming protocol using only 6 universal chunk types.
- ✅ **Generic Component Registry**: A frontend mechanism that dynamically renders components based on backend metadata.
- ✅ **Dual Capability Access**: Capability tools are both automatically executed by the pipeline AND available for LLM to call explicitly.

```
┌─────────────────┐   📡 DisplayConfig   ┌──────────────────────┐
│     Backend     │ ───────────────────► │       Frontend       │
│  (Sends Chunks + │   (in Universal     │   (Vue 3 + TS)       │
│   DisplayConfig)│      Chunks)       │ (Renders Dynamically)│
└─────────────────┘                      └──────────────────────┘
```

## 📊 **Data Flow Architecture**

### **1. Backend → Frontend Streaming with DisplayConfig**
```
Backend Agent Processing:
┌─────────────────────────────────────────────────────────┐
│ 1. Create DisplayConfig Object:                         │
│    └─ e.g., create_api_tool_display_config(...)         │
│                                                         │
│ 2. Create Universal Chunk:                              │
│    └─ create_universal_stage_chunk(...)                 │ → Frontend
│                                                         │
│ 3. Attach DisplayConfig to Chunk:                       │ → (Clean Stream)
│    └─ chunk.display_config = config.to_dict()           │
└─────────────────────────────────────────────────────────┘
                              │
                              ▼ Universal JSON Chunks (with embedded DisplayConfig)
┌─────────────────────────────────────────────────────────┐
│ Frontend Processing (Registry-Driven):                  │
│   1. Receive Chunk + DisplayConfig                      │
│   2. GenericComponentRegistry selects component         │
│   3. UniversalDisplay renders with dynamic styling      │
│   4. Specialized component handles specific metadata    │
└─────────────────────────────────────────────────────────┘
```

### **2. Dynamic Component Rendering Pipeline**
```
Universal Chunk w/ DisplayConfig → GenericComponentRegistry → UniversalDisplay → Specialized Component
           │                              │                      │                     │
           │                              │                      │                     ▼
           │                              │                      │               ToolExecutionComponent
           │                              │                      │               ApiToolComponent
           │                              │                      │               DocumentComponent
           │                              │                      │
           │                              │                      ▼
           │                              │             (Universal Wrapper)
           │                              │             Applies common styling
           │                              │             (icons, colors, priority)
           │                              │
           │                              ▼
           │                       (Selects Component)
           │                       Uses 'component_type' from
           │                       DisplayConfig to pick the
           │                       correct Vue component.
           │
           ▼
Universal JSON Chunk
{
  "type": "stage_start",
  "stage_type": "tool_call",
  "tool_name": "GitHub API",
  "display_config": {
    "component_type": "api_tool",
    "title": "🌐 GitHub API",
    "description": "GET /repos/owner/repo",
    "metadata": { "status_code": 200 }
  }
}
```

## 🧱 **Component Architecture**

### **Frontend Component Hierarchy (Backend-Driven)**
```
App.vue
└─ ChatMessageDisplay.vue
   └─ MessageContainer.vue
      └─ UnifiedTimeline.vue
         └─ GenericComponentRegistry.vue (Orchestrator)
            └─ UniversalDisplay.vue (Wrapper for common styles)
               └─ Dynamic Component (Selected by Registry)
                  ├─ ToolExecutionComponent.vue
                  ├─ ApiToolComponent.vue
                  ├─ DocumentComponent.vue
                  ├─ ProgressComponent.vue
                  ├─ StructuredContentComponent.vue
                  └─ GenericFallbackComponent.vue (Handles any unknown type)
```

### **Backend Component Architecture**
```
BaseAgent (Orchestrator)
├─ PlanningMixin → Emits DisplayConfig for planning
├─ ThinkingMixin → Emits DisplayConfig for reasoning
├─ ReflectionMixin → Emits DisplayConfig for reflection
└─ ToolExecutor
   └─ Tool Execution
      ├─ Emits DisplayConfig for tool_start (e.g., api_tool, file_tool)
      ├─ Emits DisplayConfig for tool_progress
      └─ Emits DisplayConfig for tool_result
```

## 🔧 **Key Abstractions**

### **1. DisplayConfig (The Brains)**
**Purpose**: A rich metadata object sent from the backend that tells the frontend *what* to render and *how* to configure it.
```typescript
// Abridged
interface DisplayConfig {
  component_type: 'api_tool' | 'document' | 'progress' | ...;
  title?: string;
  icon_hint?: string;
  priority?: 'high' | 'low';
  metadata?: Record<string, any>; // For component-specific data
}
```

### **2. GenericComponentRegistry (The Dispatcher)**
**Purpose**: A Vue component that acts as a factory, dynamically selecting and rendering the correct component based on the `component_type` specified in the `DisplayConfig`. If the type is unknown, it smartly defaults to `GenericFallbackComponent`.

### **3. UniversalDisplay (The Stylist)**
**Purpose**: A wrapper component (currently integrated into specialized components) that could apply consistent styling (headers, icons, priority borders, accent colors) based on the `DisplayConfig`, ensuring a uniform look and feel.

### **4. Specialized Components (The Workers)**
**Purpose**: Individual Vue components responsible for rendering specific types of content, such as `ApiToolComponent.vue` or `DocumentComponent.vue`. They receive the `DisplayConfig` and use its `metadata` to render their unique UIs.

## 🚀 **Registry-Driven Magic**

The entire system hinges on the `GenericComponentRegistry` and the `DisplayConfig`.

1.  **Backend Decides**: A tool is about to run. The backend creates a `DisplayConfig` for it, e.g., `{ component_type: 'api_tool', ... }`.
2.  **Data Transmitted**: This config is attached to a `UniversalStageChunk` and streamed to the frontend.
3.  **Frontend Receives**: The `UnifiedTimeline` gets the event containing the `DisplayConfig`.
4.  **Registry Dispatches**: It passes the event to `GenericComponentRegistry`. The registry sees `component_type: 'api_tool'` and instantly knows it needs to render the `ApiToolComponent`.
5.  **Component Renders**: The `ApiToolComponent` is created and passed the full `DisplayConfig`. It uses the `metadata` to show the API endpoint, status code, etc.

**Extensibility achieved**: To support a new "Dataframe" tool, the backend simply starts sending `component_type: 'dataframe'`. The frontend's `GenericFallbackComponent` will automatically render it. Later, a frontend developer can create a polished `DataframeComponent.vue` and add it to the registry to upgrade the UI, requiring **no further backend changes**.

## 📡 **Universal Streaming Protocol**

The 6 universal chunk types remain the same, but they are now carriers for the powerful `DisplayConfig` object, which is the primary driver for all UI rendering decisions.

### **Simplified Status Indicator System**

**Current Approach (Backend-Driven)**:
- ✅ Backend sends `stage_start` chunks with `display_config.title: "Analyzing your request..."`
- ✅ Unified stream processor automatically updates status indicator
- ✅ Frontend provides only styling (colors, icons, animations) based on status type
- ✅ Zero frontend assumptions about what stages will occur or their display text

**Flow**: `Backend Stage → display_config.title → Unified Stream → Status Indicator`

This eliminates all hardcoded frontend text and ensures the UI always reflects exactly what the backend is doing, when it's doing it.

## ⚙️ **Backend Execution Flow**

### 1. BaseAgent Lifecycle (The Orchestrator)
The `BaseAgent` class in `framework/agents/base_agent.py` is the **command center** for every request. A single call to `BaseAgent.run()` goes through these high-level phases:

| Phase | Method | Emits Chunks? | What Happens |
|-------|--------|--------------|--------------|
| **Initialization** | `_ensure_initialized()` | ❌ | Lazy-loads `llm_service`, `tool_manager`, `call_tracker`, and builds the Pydantic `AgentConfig`. |
| **Knowledge Init** | `_ensure_knowledge_initialized()` | ✅ (progress) | Builds vector DBs and dynamically registers a `knowledge_search` tool if configured. |
| **Planning** | `plan()` (from `PlanningMixin`) | ✅ | Produces a `planning` **stage** (`stage_start`, `content`, `stage_end`) so the UI can show the plan. |
| **Conversation Loop** | `_run_conversation()` | ✅ | Up to `MAX_TURNS` of LLM → tool(s) → LLM iterations. |
| **Tool Execution** | `_execute_tools()` → **ToolExecutor** | ✅ | Runs tools concurrently and streams `tool_start`/`tool_progress`/`tool_end` chunks. |
| **Thinking** | `think()` (from `ThinkingMixin`) | ✅ | Optional reasoning after each tool batch. |
| **Reflection** | `reflect()` (from `ReflectionMixin`) | ✅ | Optional post-answer self-critique pass. |
| **Error Handling** | various | ✅ (`error`) | Any exception is wrapped into a universal `error` chunk so the UI never breaks. |

A **stream handler** (set by the FastAPI endpoint) receives each chunk as soon as it is created, enabling true server-push streaming.

### 2. Streaming vs. Non-Streaming
• If the HTTP caller sets `stream=true`, the endpoint attaches a coroutine `stream_handler(chunk_dict)` to the agent. Every time `BaseAgent` (or a tool / sub-agent) creates a chunk, it `awaits` this handler – the chunk is **piped to the client immediately**.<br/>
• If `stream=false`, no handler is provided. The same code path executes, but chunks are collected in memory and returned at the end as a normal response.

The internal code therefore **never branches on streaming**, keeping the core logic identical.

### 3. Tool Execution Pipeline
`BaseAgent` delegates all tool work to `framework/tools/tool_executor.py`:

```
BaseAgent._execute_tools()
 └─ ToolExecutor.execute_tools_concurrently()
     ├─ validate args (JSON → Pydantic)
     ├─ emit TOOL_START
     ├─ run tools   (async, with RetryManager + timeouts)
     │    └─ if tool is a sub-agent ⇒ same stream_handler is inherited
     ├─ emit TOOL_PROGRESS  (from tools/sub-agents)
     ├─ emit TOOL_END  (serialized result)
     └─ on error ⇒ emit ERROR chunk
```

A **single helper** `ToolProgressChunk` powers fancy progress UIs without the agent caring about the frontend.

## 🛠️ **Decorator System (@tool / @agent)**

### @tool – Zero-Boilerplate Tool Registration
`framework/tools/decorators.py` turns any async (or even sync / async-generator) Python function into a fully-typed, retriable, OpenAI-compatible tool:

1. **Docstring mining**: Parameter descriptions & doctest examples are parsed to auto-document the tool.
2. **Schema synthesis**: An **enhanced** Pydantic model **and** OpenAI function schema are generated from type hints.
3. **Deferred registration**: A thin wrapper with metadata is pushed onto a global queue. Real objects are created at startup – this avoids import-ordering nightmares.
4. **Retry & streaming**: Built-in fields like `max_retries`, `retry_strategy`, `timeout`, etc. translate directly into runtime behaviour handled by `ToolExecutor`.
5. **Sub-agent tools**: When `callable_type='sub_agent'`, the decorator automatically injects a wrapper that spins up the child agent and pipes its stream back to the parent.

### @agent – Declarative Agent Configuration
The `@agent` decorator stores static metadata on an `Agent` subclass: human-readable `name`, `description`, icons for the UI, default `llm_config`, and **capability toggles** (`enable_planning`, `enable_reasoning`, `enable_self_reflection`, etc.). At runtime `BaseAgent` merges these defaults with any overrides passed to the constructor or API.

• Want a **planning-only** agent? `@agent(enable_planning=True, enable_reasoning=False, enable_self_reflection=False)`.<br/>
• Need a **sub-agent**? Combine `@agent` with `@register_agent(master_agent="MasterAgent")` and the decorator machinery auto-generates an input schema so the master can call it like a normal tool.

## 🧠 **Capability Mixins (Planning, Thinking, Reflection, Retrieval)**

Mixin | Trigger Point | What It Does | Chunk Stage Type | Typical UI Component
------|--------------|-------------|------------------|----------------------
`PlanningMixin` | Before first LLM call (after retrieval) | Generates a step-by-step plan so tools can execute in batches. | `planning` | `StructuredContentComponent`
`ThinkingMixin` | After **each** tool batch | Analyses tool results and decides next action. | `thinking` | `StructuredContentComponent`
`ReflectionMixin` | After final answer | Self-critiques the answer; may run another tool/LLM turn if unsatisfied. | `reflection` | `StructuredContentComponent`
`KnowledgeMixin` | Before planning (if enabled) | Provides retrieval-augmented generation via FAISS vector DBs. | `tool_*`/`knowledge_*` | `DocumentComponent` or custom

Because each mixin **emits universal stage chunks with its own `stage_type`**, the frontend can render a progress bar, collapsible panel, or any future visualization **without touching backend code**.

---

### 🔄 End-to-End Call Sequence (Streaming)
```
Client ➜ /chat
       └── POST  stream=true
            │
Backend (FastAPI endpoint)
  │ 1. Create Agent instance
  │ 2. agent.set_stream_handler(send_sse)
  │ 3. await agent.run(...)
  │
  └─► BaseAgent
        ├─ planning (chunks...)
        ├─ LLM turn 1  (content chunk)
        ├─ tool_start / progress / tool_end (chunks...)
        ├─ thinking (chunks...)
        ├─ LLM turn 2
        ├─ reflection (chunks...)
        └─ final content chunk  ✅
```

Every arrow above is literally a `yield` of a **plain dict** that conforms to the 6-chunk schema – small, serializable, and testable.

---

That's the **backend big picture**: powerful mixins, declarative decorators, rock-solid execution plumbing, all surfaced to the UI through the same simple streaming contract.

## Core Components

- **BaseAgent**: The central orchestrator for agent execution, supporting planning, retrieval, tool execution, reasoning, and reflection.
- **RetrievalMixin**: A mixin that encapsulates retrieval toggling and delegates to the global `retrieve_context` function, ensuring a clean and modular agent API.
- **KnowledgeBaseRegistry**: A global singleton that manages knowledge base managers, ensuring efficient resource sharing across agents.
- **GenericComponentRegistry**: A central dispatcher for backend-driven components, rendering based on `DisplayConfig` metadata.

## Execution Flow

1. **Agent Initialization**:
   - The `@agent` decorator configures the agent with capabilities (planning, retrieval, reasoning, reflection).
   - The `RetrievalMixin` provides a `has_retrieval` toggle and a `retrieve` method.

2. **Retrieval Phase**:
   - If `enable_retrieval` is true, the agent calls `self.retrieve`, which delegates to the global `retrieve_context` function.
   - The `KnowledgeBaseRegistry` provides access to shared knowledge bases.

3. **Planning, Tool Execution, Reasoning, and Reflection**:
   - The agent executes planning, tool calls, reasoning, and reflection phases as configured.
   - Each phase is toggled via the agent's configuration.

4. **Backend-Driven Rendering**:
   - The backend sends a `DisplayConfig` object to the frontend.
   - The `GenericComponentRegistry` selects and renders the appropriate Vue component based on the `component_type`.

## Key Features

- **Modularity**: Capabilities are encapsulated in mixins, making the agent system extensible and maintainable.
- **Efficiency**: Knowledge bases are shared globally, avoiding redundant loading and ensuring DRY principles.
- **Backend-Driven UI**: The frontend acts as a universal rendering engine, dynamically displaying components based on backend metadata.

## Migration Notes

- The previous system of frontend-driven content parsing has been replaced by a backend-driven approach.
- The `GenericComponentRegistry` is now the single source of truth for component selection.
- The `RetrievalMixin` and `KnowledgeBaseRegistry` ensure a clean and efficient retrieval system.

# Agent Framework Architecture Overview

This document provides a comprehensive overview of the agent framework architecture, including the recent Universal Composability implementation.

## Core Architecture Principles

1. **Backend-Driven Rendering**: All UI state and content comes from the backend
2. **Universal Chunk Streaming**: Consistent streaming patterns across all components
3. **Modular Capabilities**: Extensible capability system for agents
4. **Universal Composability**: Any component can call any other component
5. **Rich Progress Tracking**: Detailed progress streaming for all operations

---

## Final Simplified Architecture: Capabilities as Tools

After the complete capability-to-tool conversion, we now have the cleanest possible architecture:

### Core Components

1. **BaseAgent** - Streamlined agent class
   - Uses standard `_run_conversation()` method
   - Calls capability tools through normal tool execution
   - No special capability calling logic needed

2. **Capability Tools** - Regular tools in `framework/tools/internal/`
   - `planning()` - Generate structured plans (decorated with `@tool`)
   - `reasoning()` - Perform step-by-step analysis (decorated with `@tool`)
   - `reflection()` - Improve response quality (decorated with `@tool`)
   - `retrieval()` - Search knowledge bases (decorated with `@tool`)
   - All use `ToolProgress` for consistent streaming

3. **Tool System** - Unified execution model
   - External tools (web search, APIs, etc.)
   - Capability tools (planning, reasoning, etc.)
   - Knowledge tools (knowledge search)
   - All registered and executed the same way

### How It Works

**Dual Capability Access Model**: Capability tools work in two complementary ways:

1. **Automatic Pipeline Execution**: The agent automatically calls capability tools at the right moments:
   - `retrieval()` - Before conversation starts (if enabled)
   - `planning()` - Before first LLM turn (if enabled)  
   - `reasoning()` - After each tool execution (if enabled)
   - `reflection()` - After final response with refinement loops (if enabled)

2. **LLM-Driven Tool Calling**: The LLM can also explicitly call capability tools when needed:

```python
# LLM can call any tool, including capability tools:
{
  "tool_calls": [
    {"name": "planning", "arguments": {"query": "...", "agent_name": "MasterAgent"}},
    {"name": "web_search", "arguments": {"query": "..."}},
    {"name": "reasoning", "arguments": {"query": "...", "plan_steps": [...]}}
  ]
}
```

**Standard Tool Execution**: All tools (automatic and LLM-requested) go through the same execution path:

```python
# In BaseAgent._run_conversation()
async for chunk in self.execute_tools(
    tool_calls=enriched_tool_calls,
    conversation_history=current_messages_for_turn,
    execution_context=agent_chunk_context
):
    yield chunk
```

**Unified Streaming**: Whether called automatically or by the LLM, all capability tools use the same `ToolProgress` streaming format for consistent user experience.

### Benefits

- **🎯 Maximum Simplicity**: No special capability logic, just tools
- **🔄 LLM-Driven**: LLM decides when to use capabilities naturally
- **⚡ Unified Execution**: One execution path for everything
- **📊 Consistent Progress**: Same streaming format for all operations
- **🛠️ Easy Extension**: Add new capabilities as regular tools
- **🐛 Simple Debugging**: Standard tool execution, easy to trace

### What We Removed

1. **BaseCapabilityMixin** - Complex capability system
2. **Capability Mixins** - PlanningMixin, ReasoningMixin, etc.
3. **Custom Capability Calling** - `_call_capability_tool()` method
4. **Multiple Progress Systems** - Now just `ToolProgress`
5. **Registration Complexity** - Capabilities auto-register as tools
6. **Special Phases** - No hardcoded planning/reasoning/reflection phases

### The Result

**Before**: Complex capability system with mixins, custom calling, multiple progress formats
**After**: Simple tools that the LLM calls naturally, unified progress streaming

The system is now as simple as possible while maintaining all functionality. Capabilities are just tools, and tools are just functions that the LLM can call when needed.

---

## 🔄 **Recent Major Achievement: Tool Call Data Format Standardization**

### ✅ **Completed: Universal Tool Call Format with Intelligent Sub-Agent Detection**

We have achieved true single-format architecture for tool calls throughout the entire system:

#### **Breakthrough: OpenAI Format Everywhere**
- **Single Universal Format**: Extended OpenAI tool call format used throughout entire codebase
- **Zero Conversion Layers**: Eliminated all format conversion functions and complex classes
- **API Compatibility**: Extra fields safely ignored by OpenAI API - no cleaning needed
- **Dramatic Simplification**: Reduced tool call related code by ~80%

#### **Format Structure**
```json
{
  "id": "call_123",
  "type": "function", 
  "function": {
    "name": "tool_name",
    "arguments": "{\"param\": \"value\"}"
  },
  "_context": {
    "tool_type": "sub_agent",
    "execution_context": {...},
    "stream_handler": {...}
  }
}
```

#### **Intelligent Sub-Agent Detection**
- **Automatic Detection**: System automatically detects sub-agents via `CallType.SUB_AGENT` inspection
- **Agent-Aware Enrichment**: Uses agent's tool manager for accurate detection
- **Graceful Fallback**: Falls back to global registry if agent context unavailable
- **Zero Configuration**: No manual sub-agent marking required

#### **Key Functions**
- **`enrich_tool_calls()`**: Single utility function that adds `_context` fields
- **`_detect_tool_type()`**: Intelligent sub-agent detection via callable_type inspection
- **Tool Execution**: ToolExecutor works directly with enriched OpenAI format

#### **Benefits Achieved**
- ✅ **Architectural Purity**: Single format eliminates complexity
- ✅ **Testing Simplicity**: Plain dictionaries throughout - no hybrid objects
- ✅ **Performance**: Zero conversion overhead
- ✅ **Maintainability**: One format to understand and debug
- ✅ **Intelligence**: Automatic sub-agent detection without configuration
- ✅ **Future-Proof**: OpenAI compatibility ensures longevity

#### **Tool Call Data Flow (Simplified)**
```
LLM Response (OpenAI format)
    ↓
enrich_tool_calls() (add _context)
    ↓
ToolExecutor (uses OpenAI format directly)
    ↓
Frontend (helper functions extract data)
    ↓
OpenAI API (ignores extra _context fields)
```

**No conversion layers, no complex classes, just enriched OpenAI format throughout.**

### ✅ **Completed: Capability Tool Result Standardization**

We have standardized all capability tools to use the `ToolResponse` pattern for maximum resilience and consistency:

#### **Problem Solved**
- **Before**: BaseAgent was hardcoding field names like `"reasoning_steps"`, `"adequate"`, `"plan_steps"`, `"documents"`
- **Before**: Tools were yielding raw dictionaries instead of standardized responses
- **Before**: Tight coupling between BaseAgent and individual tool implementations

#### **Standardized Pattern**
All capability tools now follow the consistent pattern:
1. **During Execution**: Yield `ToolProgress` chunks for streaming updates
2. **Final Result**: Yield `ToolResponse` object with standardized structure

```python
# Tools yield progress during work
yield ToolProgress.start("phase_name", "Starting work...")
yield ToolProgress.update("phase_name", "Making progress...")

# Tools end with standardized response
yield ToolResponse(
    name="tool_name",
    result={"key": "value"},  # Tool-specific data structure
    call_id=tool_call_id
)
```

#### **BaseAgent Detection Pattern**
```python
# Generic detection - no hardcoded field names
async for chunk in capability_tool(...):
    if isinstance(chunk, ToolResponse):
        result = chunk.result  # Access tool result generically
        break
    else:
        yield chunk  # Stream progress chunks
```

#### **Standardized Tools**
- ✅ **Planning**: `ToolResponse(name="planning", result={"requires_plan": bool, "plan_steps": []})`
- ✅ **Reasoning**: `ToolResponse(name="reasoning", result={"reasoning_steps": [], "conclusions": ""})`
- ✅ **Reflection**: `ToolResponse(name="reflection", result={"adequate": bool, "critique": ""})`
- ✅ **Retrieval**: `ToolResponse(name="retrieval", result={"documents": [], "total_found": int})`

#### **Benefits Achieved**
- ✅ **Resilient**: No hardcoded field detection - works with any tool result structure
- ✅ **Extensible**: New capability tools can be added without BaseAgent changes
- ✅ **Consistent**: All tools follow same `ToolProgress` → `ToolResponse` pattern
- ✅ **Clean Architecture**: Clear separation between tool implementation and BaseAgent orchestration
- ✅ **Error Handling**: Tools handle their own errors; BaseAgent relies on tool's proper error handling

#### **Tool Result Flow**
```
Capability Tool → ToolProgress (streaming) → ToolResponse (final) → BaseAgent (generic handling)
```

**Universal pattern eliminates tool-specific coupling and hardcoded field dependencies.**

---

# Cleaned Up Prompt System Architecture

## Overview
The `system_prompts.py` file has been completely restructured and cleaned up to provide a comprehensive, organized prompt system supporting all agent capabilities and context integration.

## File Structure

### **Section 1: Base System Prompts**
- `DEFAULT_BASE_SYSTEM_PROMPT`: Core agent behavior and instructions

### **Section 2: Capability Execution Prompts** 
These prompts are used by capability tools for LLM calls:
- `DEFAULT_PLANNING_PROMPT`: For structured planning with JSON output
- `DEFAULT_REASONING_PROMPT`: For step-by-step reasoning analysis  
- `DEFAULT_SELF_REFLECTION_PROMPT`: For response adequacy assessment
- `DEFAULT_REFINEMENT_PROMPT`: For improving inadequate responses
- `DEFAULT_QUERY_REWRITE_PROMPT`: For optimizing retrieval queries

### **Section 3: Context Integration Prompts**
These prompts frame capability outputs when integrating them into conversation history:
- `DEFAULT_RETRIEVAL_CONTEXT_PROMPT`: Frames knowledge retrieval results
- `DEFAULT_PLANNING_CONTEXT_PROMPT`: Frames planning outputs
- `DEFAULT_REASONING_CONTEXT_PROMPT`: Frames reasoning analysis  
- `DEFAULT_REFLECTION_CONTEXT_PROMPT`: Frames reflection critique (when inadequate)

### **Section 4: Formatting Helper Functions**
Rich JSON data formatters for context templates:
- `format_plan_steps()`: Numbered list formatting
- `format_reasoning_steps()`: Numbered analysis points
- `format_key_insights()`: Bulleted insights
- `format_documents()`: Source-attributed document previews

### **Section 5: Utility Functions**
General prompt construction utilities:
- `get_current_time_info()`: Date/time information
- `format_datetime_section()`: Date/time formatting
- `format_examples()`: Example formatting for prompts
- `format_context_section()`: Structured context formatting
- `format_tools_section()`: Tool definitions for system prompts
- `format_reasoning_prompt()`: Reasoning prompt construction
- `flatten_dict()`: Dictionary flattening utility

### **Section 6: Main System Prompt Construction**
- `get_system_prompt()`: Primary function that builds complete system prompts for agents

## Key Improvements Achieved

### **1. Eliminated Duplicates**
- Removed duplicate `get_system_prompt` functions
- Consolidated scattered prompt definitions
- Removed redundant utility functions

### **2. Clear Organization**
- Logical section grouping with clear headers
- Capability execution vs context integration separation
- Helper functions grouped by purpose

### **3. Comprehensive Coverage**
Every capability now has:
- **Execution Prompt**: For the capability tool's LLM call
- **Context Integration Prompt**: For framing the output in conversation
- **Formatting Helper**: For rich JSON → template transformation

### **4. Circular Import Resolution**
- Moved BaseAgent prompt imports to lazy imports
- Eliminated circular dependency between `prompts` ↔ `framework`
- All prompts now safely importable

### **5. Rich JSON Support**
All context integration prompts support rich JSON data:
```python
# Planning context can access all fields
DEFAULT_PLANNING_CONTEXT_PROMPT.format(
    thoughts=result["thoughts"],
    step_count=len(result["plan_steps"]),
    formatted_steps=format_plan_steps(result["plan_steps"])
)
```

## Complete Capability Flow

Each capability now follows a complete, standardized flow:

1. **Tool Execution**: Uses capability execution prompt → Returns rich JSON
2. **Context Integration**: BaseAgent uses context integration prompt + formatting helpers
3. **Conversation Addition**: Professional, structured context added to conversation

This provides both **data fidelity** (rich JSON preserved) and **professional presentation** (well-formatted context templates).
