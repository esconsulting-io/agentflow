Python Best Practices — Quick-Reference Guide
For the agentic AI platform (Python 3.11, Vue 3, TS).

## Tool Call Data Format Best Practices

### Universal OpenAI Format Usage
- **Always use enriched OpenAI format**: `{"id": "call_123", "type": "function", "function": {...}, "_context": {...}}`
- **Use `enrich_tool_calls()`**: Single enrichment point for adding context fields
- **Pass agent_instance**: Enable intelligent sub-agent detection via agent's tool manager
- **No format conversion**: Work directly with OpenAI format throughout the pipeline

### Sub-Agent Detection Patterns
```python
# ✅ Good: Agent-aware enrichment
enriched_calls = enrich_tool_calls(
    tool_calls, 
    agent_instance=self,  # Enable intelligent detection
    execution_context=context
)

# ✅ Good: Detect tool type
tool_type = _detect_tool_type(tool_name, agent_instance=self)
if tool_type == "sub_agent":
    # Handle sub-agent specific logic
```

### Testing with Standardized Format
```python
# ✅ Good: Simple dictionary mocking
mock_tool_call = {
    "id": "call_123",
    "type": "function",
    "function": {
        "name": "test_tool",
        "arguments": '{"param": "value"}'
    },
    "_context": {
        "tool_type": "regular"
    }
}

# ❌ Avoid: Complex hybrid objects or format conversion
```

### Context Field Guidelines
- **Use `_context` namespace**: All enrichment fields go under `_context`
- **Keep minimal**: Only add fields needed for execution
- **Document structure**: Clear typing for `_context` contents
- **Preserve compatibility**: Extra fields safely ignored by OpenAI API

### Error Handling
```python
# ✅ Good: Graceful detection failure handling
try:
    tool_type = _detect_tool_type(tool_name, agent_instance)
except Exception as e:
    logger.warning(f"Tool type detection failed: {e}")
    tool_type = "regular"  # Safe default
```

## Capability Tool Result Patterns

### Standard ToolResponse Pattern
All capability tools must follow the `ToolProgress` → `ToolResponse` pattern:

```python
# ✅ Good: Standard capability tool pattern
@tool(agent="MyAgent", tags=["capability"])
async def my_capability_tool(
    query: str,
    agent_name: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[Any, None]:
    tool_call_id = kwargs.get('llm_tool_call_id', f"my_tool_{uuid.uuid4().hex[:8]}")
    
    try:
        # Phase 1: Start work
        yield ToolProgress.start(
            phase="processing",
            message="Starting processing..."
        )
        
        # Do work...
        result = {"key": "value"}
        
        # Phase 2: Complete work
        yield ToolProgress.complete(
            phase="processing",
            message="Processing completed"
        )
        
        # Final: Yield standardized response
        yield ToolResponse(
            name="my_capability_tool",
            result=result,
            call_id=tool_call_id
        )
        
    except Exception as e:
        yield ToolProgress.error(
            tool_call_id=tool_call_id,
            phase="error",
            phase_name="Error",
            message=f"Processing failed: {str(e)}"
        )
        yield ToolResponse(
            name="my_capability_tool",
            result=None,
            call_id=tool_call_id,
            error=str(e),
            error_type=type(e).__name__
        )
```

### BaseAgent Integration Pattern
```python
# ✅ Good: Generic ToolResponse detection in BaseAgent
async for chunk in capability_tool(...):
    if isinstance(chunk, ToolResponse):
        result = chunk.result  # Generic access to any tool's result
        break
    else:
        yield chunk  # Stream progress chunks

# ❌ Avoid: Hardcoded field detection
if isinstance(chunk, dict) and "specific_field" in chunk:
    result = chunk  # Brittle - breaks when tool changes
```

### Error Handling in Capability Tools
```python
# ✅ Good: Tools handle their own errors completely
async def capability_tool(...):
    try:
        # Tool logic
        yield ToolResponse(name="tool", result=data, call_id=call_id)
    except Exception as e:
        # Tool handles error internally
        yield ToolResponse(
            name="tool", 
            result=None, 
            call_id=call_id,
            error=str(e),
            error_type=type(e).__name__
        )

# ✅ Good: BaseAgent trusts tool error handling
async for chunk in capability_tool(...):
    if isinstance(chunk, ToolResponse):
        # No need for try/catch - tool already handled errors
        break
    else:
        yield chunk

# ❌ Avoid: Redundant error handling in BaseAgent
try:
    async for chunk in capability_tool(...):
        # ...
except Exception as e:
    # Tool should handle its own errors
    logger.error(f"Tool failed: {e}")  # Redundant
```

### Tool Result Structure Guidelines
- **Keep result structure flexible**: Tools can return any dict structure in `result` field
- **Document expected fields**: Clearly document what fields the tool typically returns
- **Handle missing fields gracefully**: Use `.get()` with defaults when accessing result fields
- **No required fields**: BaseAgent should work even if tool result structure changes

```python
# ✅ Good: Flexible result access
if result and result.get("reasoning_steps"):
    # Handle reasoning steps if present
    
# ✅ Good: Graceful fallback
documents = result.get("documents", []) if result else []

# ❌ Avoid: Assuming specific structure
reasoning_steps = result["reasoning_steps"]  # May break if tool changes
```

## Avoiding Redundant Error Handling

### Capability Tool Error Handling Philosophy
Our standardized ToolResponse pattern eliminates the need for redundant error handling:

```python
# ✅ Good: Trust tool's internal error handling
async for chunk in capability_tool(...):
    if isinstance(chunk, ToolResponse):
        result = chunk.result  # Tool already handled all errors
        if chunk.error:
            # Tool properly reported error in ToolResponse
            logger.warning(f"Tool failed: {chunk.error}")
        break
    else:
        yield chunk  # Stream progress

# ❌ Avoid: Redundant try/catch around capability tools
try:
    async for chunk in capability_tool(...):
        # ... tool already handles its own errors
except Exception as e:
    # This is redundant - tool should handle internally
    logger.error(f"Tool failed: {e}")
```

### Error Handling Layer Responsibilities
- **Tool Level**: Handle all internal errors, yield ToolResponse with error info
- **BaseAgent Level**: Trust tool error handling, process ToolResponse generically  
- **API Level**: Handle orchestration errors (invalid requests, context issues)

### When to Add Error Handling
```python
# ✅ Good: Handle orchestration-level errors
try:
    async for chunk in self._run_conversation(...):
        yield chunk
except Exception as e:
    # Agent-level orchestration error with context
    raise AgentExecutionError(f"Agent '{self.name}' failed: {e}") from e

# ✅ Good: Handle tool detection/loading errors
try:
    tool_instance = self.tool_manager.get_tool(tool_name)
except ToolNotFoundError as e:
    # System-level error - tool doesn't exist
    return ToolResponse(error=f"Tool not found: {tool_name}")

# ❌ Avoid: Wrapping tool execution that already handles errors
try:
    result = await tool.execute()  # Tool handles its own errors
except Exception as e:
    # Redundant - tool should have handled this
    logger.error(f"Tool failed: {e}")
```

### Anti-Patterns to Avoid
1. **Double Error Logging**: Tool logs error + BaseAgent logs same error
2. **Error Wrapping**: Taking tool's ToolResponse.error and wrapping in new exception
3. **Overly Broad Catches**: `except Exception` around code that should handle specific errors
4. **Missing Error Context**: Logging errors without sufficient context for debugging

### Logging Level Guidelines
- **DEBUG**: Internal state, progress updates, successful operations
- **INFO**: Important milestones, configuration changes, successful completions
- **WARNING**: Recoverable errors, fallbacks, deprecated usage
- **ERROR**: Unrecoverable errors, system failures, invalid configurations

```python
# ✅ Good: Appropriate logging levels
logger.debug(f"Added {len(steps)} plan steps to context")  # Internal progress
logger.info(f"Agent '{self.name}' started with {len(tools)} tools")  # Milestone
logger.warning(f"Tool type detection failed, using default")  # Recoverable
logger.error(f"Agent configuration invalid: {error}")  # System failure
```

## 1 Project & Dependency Hygiene
pyproject.toml first-class citizen (Poetry/PDM or Hatch) for deterministic builds.

Keep service skeleton: src/, tests/, docs/, scripts/, pyproject.toml, README.md.

2 Style, Formatting & Types
Auto-format with black; lint with ruff (PEP 8 + extra rules).

100-char lines for side-by-side review ease.

PEP 484 typing everywhere; treat --strict mypy errors as build breakers.

Docstrings → PEP 257 + Google style; explain why, not just what.

Prefer f-strings, pathlib, enum.Enum, and dataclasses over ad-hoc tuples.

3 Design for Clarity & Simplicity
One module = one public concept.

SRP: functions < 40 LOC; classes rarely > 200 LOC.

Favor composition / pure functions; limit inheritance depth to 1.

Pass data as immutable objects (@dataclass(frozen=True) or mappingproxy).

Avoid "clever" comprehensions; split into named helpers when logic > 1-liner.

4 Error Handling
EAFP > LBYL: try/except around the smallest failing block.

Raise custom domain exceptions (e.g. SalesforceAuthError).

Chain errors with raise ... from exc to keep traceback.

Never swallow with bare except:; log and re-raise or convert.

5 Async & Concurrency
I/O-heavy calls (simple_salesforce, Snowflake, Google APIs) inside async def using asyncio.to_thread for blocking SDKs.

Use asyncio.gather(*tasks, return_exceptions=False); cancel on failure.

Shared state → asyncio.Lock() or queue; avoid race-prone globals.

6 Performance & Memory
Lazy Evaluation Patterns: Use generators and yield extensively; prefer itertools over list comprehensions for large datasets. Consider __slots__ for memory-critical classes.

Async/Await Discipline: Structure async code with proper context propagation (contextvars), use asyncio.gather() with return_exceptions=True, and implement proper cancellation handling with asyncio.shield() when needed.

Prefer built-ins/itertools over manual loops.

functools.lru_cache for deterministic pure-function results.

7 Testing Discipline
pytest + pytest-asyncio → fast, isolated, deterministic.

Target ≥ 90 % statement coverage, but test behaviors, not lines.

Use fixtures ↔ dependency inversion; mock network I/O with respx/pytest-httpx.

Hypothesis for property-based tests around critical parsing logic.

8 Logging & Observability
Structured logs with structlog → JSON for trace pipelines.

Include conversation, message, call, agent, etc. IDs; never log secrets or PII.

9 Debugging Workflow
Reproduce with the smallest failing script.

Add temporary logging over prints; keep it when it adds long-term value. Always remove temporary logging after fix.

10 Documentation & Knowledge Sharing
Architecture Decision Records (ADR) for every non-obvious choice.

High-level diagrams (Diagrams-as-Code, e.g. diagrams lib).

Every PR > ~50 LOC must update docs or explicitly mark "docs-n/a".

11 Code Review Checklist (⇓ copy into PR template)
 Clear purpose & linked ticket/RFC

 Naming self-explanatory

 No dead/commented code

 Added/updated tests & docs

 Simpler alternative considered?

12 Critical-Thinking Habits
Start with a one-page design doc ↔ clarify scope, constraints, trade-offs.

Identify assumptions; list how to falsify them.

Spike unknowns before committing to architecture.

Prefer iterative delivery (vertical slices) over "big bang".

Conduct post-mortems for defect escapes; enrich the checklist above.

13 Security & Compliance
Enforce least privilege for API keys (rotate & store in AWS SSM/GCP Secret Mgr).

Validate external inputs (pydantic or attrs validators).

Keep third-party licenses documented; avoid copyleft in proprietary code.

14 CI/CD & Release
TBD

15 When to Reach for Non-Python Solutions
CPU-bound hot paths → vectorized pandas/NumPy, Cython, or offload to Rust/Go micro-service.

Heavy ETL → prefer SQL in-warehouse (Snowflake or DuckDB) over Python loops.

Front-end logic or UI state → keep in Vue/TypeScript, not Python.


Remember: "Simple is better than complex" (The Zen of Python). Default to the standard library, write for humans first, and optimize only after profiling proves the need.

"Go slow now to go fast later." 

When Extensibility ≠ Over-Engineering
YAGNI still applies: abstract what varies now or soon; keep concrete the truly stable.

Prefer duplication over premature abstraction; extract only on third use.

Document intentional duplication in TODO footer so future devs know it's deliberate.

Anticipate future concerns and roadmap items. Build today for what we plan to support tomorrow.

Do not overfit your solution to a single feature. Future proof all your work.

Guardrails for Future Refactor
100 % type-checked public surface (from __future__ import annotations + mypy --strict).

Unit tests around ports (contract level), not adapters; adapters get integration or contract tests.

Mutation tests (mutmut, cosmic-ray) on core algorithms; they reveal brittle code early.

Lean on Dependency Injection
Pass dependencies into constructors (def __init__(self, sf: SalesforcePort, cache: CachePort):).

Default wiring in a single composition root (FastAPI startup, CLI main()), which tests can override.


Define Contracts First
Tiny Protocol / ABC per capability (e.g., class IssueTracker(Protocol): ...).

JSON Schema / Pydantic models for every payload → version them (SemVer).

Adopt OpenAPI for service boundaries; generate stubs/types for TS, Python, and docs in one shot.

Architect for Plug-Ins, not One-Offs
Ports & Adapters (Hexagonal) – Everything outside the core (APIs, DB, UI) is an adapter behind an agreed port.

Python entry-points or importlib.metadata: auto-discover new connectors without touching the core.

Config-over-Code – Drive connector choice via YAML/env, never with if source == ... branches.


Pythonic Idioms & Clarity

Embrace the Zen of Python: "Explicit is better than implicit," "Flat is better than nested."

Context Managers & Resource Safety: use with for files, locks, DB transactions, temp dirs—even your own objects (__enter__/__exit__).

EAFP & Sentinel Defaults: prefer try/except over if None checks, and use a unique object (_sentinel = object()) instead of None for keyword defaults.

Kw-only Arguments for Evolution: make new flags keyword-only (def fn(a, b, *, new_flag=False)) so you can add parameters later without breaking callers.

Idiomatic Looping: prefer enumerate, zip, itertools and comprehensions for readability; avoid C-style indexing.

API Design & Contract Stability

Protocols & ABCs First: define your "what" as a Protocol/abstract base class before writing implementations.

Typed Data Models: expose only Pydantic/@dataclass(frozen=True) models in your public API; change internals without moving the surface.

Deprecation Path: when you need to break/change an API, first emit a warnings.warn(..., DeprecationWarning) for one major release before removal.

Plugin & Extension Architecture

Entry-Points for Discovery: leverage setuptools entry points (or importlib.metadata) so new connectors/layers drop in without core changes.

Hooks & Callbacks: define clear extension hooks (events or registry patterns) rather than hard-coding feature checks.

Config-over-Code: drive behavior via YAML/env/config objects; avoid if feature_x_enabled: scattered in logic.


Advanced Type System Usage
Generic Constraints: Use TypeVar with bounds and constraints (TypeVar('T', bound=Protocol)), leverage ParamSpec for decorator typing, and Concatenate for partial application patterns.

• `typing.Self`, `typing.Protocol` + `@override` (typing_extensions) to make refactors safer.  
• `Never` / `NoReturn` for functions that always raise or `sys.exit`, enabling tighter exhaustiveness checks.


Runtime Type Validation: Use typing.TYPE_CHECKING to separate runtime from static analysis imports; consider beartype or typeguard for runtime validation of critical boundaries.

Literal Types & Overloads: Use Literal types for string/enum constraints and @overload for complex function signatures with different return types.

Concurrency & Distribution Patterns
Thread-Safe Singletons: Implement proper singleton patterns with threading.Lock or use module-level instances; avoid naive global state.

• Prefer anyio for library-level APIs → async portability (trio & asyncio).  
• `asyncio.run(main())` is the only top-level entry; avoid event-loop nesting.  
• Use `async_timeout.timeout()` (or async-pg's pattern) rather than handwritten timers.

Queue-Based Architecture: Design with asyncio.Queue or multiprocessing.Queue for decoupling; implement proper backpressure handling.

Graceful Shutdown: Handle SIGTERM/SIGINT properly with cleanup routines and resource finalization.

State Management & Context
Context Propagation: Use contextvars for request-scoped data (user ID, trace ID, permissions). Avoid passing context objects through every function call.

LLM-Specific Patterns
Prompt Template Composition: Build composable prompt templates that can be mixed and matched. Use dependency injection for prompt strategies.

Response Parsing Pipelines: Create composable parsers that can handle partial responses, errors, and different LLM output formats.
Model-Agnostic Interfaces: Abstract away specific LLM APIs behind common interfaces. New models should plug in without changing agent code.
Error Handling & Resilience
Retry Strategies: Implement exponential backoff with jitter for LLM calls. Make retry policies configurable per agent type.
Partial Failure Handling: Design agents to degrade gracefully when some capabilities are unavailable. Use circuit breakers for external dependencies.
Tracing & Debugging: Implement distributed tracing for agent workflows. Each decision point should be traceable with context.

Structured Output Enforcement: Always consider JSON schema validation, function calling, or constrained generation rather than parsing free-form text. Implement retry logic with schema corrections.

Progressive Enhancement: Design UIs that work with partial data and progressively enhance as more information arrives.

### LLM Configuration Override

When agents execute with model/temperature overrides, these should be propagated to capability tools:

```python
# In BaseAgent.execute_tools()
if llm_config_override:
    logger.debug(f"Applying LLM config override to {len(tool_calls)} tool calls: {llm_config_override}")
    for tool_call in tool_calls:
        if "_context" not in tool_call:
            tool_call["_context"] = {}
        tool_call["_context"]["llm_config_override"] = llm_config_override

# In capability tools (planning, reasoning, reflection)
llm_config_override = kwargs.get('_context', {}).get('llm_config_override')
if llm_config_override:
    logger.debug(f"Applying LLM config override to {tool_name}: {llm_config_override}")
    llm_config.update(llm_config_override)
```

**Key Points:**
- Override is passed via `_context.llm_config_override` field
- `enrich_tool_calls()` preserves existing context when enriching
- All capability tools (planning, reasoning, reflection) support overrides
- Retrieval tool doesn't need overrides (no LLM calls)

### **CRITICAL: Configuration Management - No Nested Defaults**

#### **The Rule: Never Use Nested Defaults in Business Logic**
```python
# ❌ WRONG - Masks configuration problems
def process_request(config):
    model = config.get("model", "gpt-4o-mini")  # Hides missing config
    temperature = config.get("temperature", 0.7)  # Band-aid solution
    
# ✅ CORRECT - Fails fast on missing required config
def process_request(config):
    model = config["model"]  # Raises KeyError if missing - good!
    temperature = config.get("temperature", 0.7)  # Optional with documented default
```

#### **Why This Matters**
- **Fail Fast**: Missing required configuration should cause immediate failure, not silent defaults
- **Debugging**: Silent defaults mask configuration issues and make debugging harder
- **Explicit Intent**: Required vs optional configuration should be clear in code
- **Production Safety**: Better to fail at startup than run with wrong configuration

#### **Configuration Validation Pattern**
```python
# ✅ BEST: Validate configuration at startup
class LLMConfig:
    def __init__(self, config_dict: Dict[str, Any]):
        # Required fields - will raise KeyError if missing
        self.model = config_dict["model"]
        self.api_key = config_dict["api_key"]
        
        # Optional fields with documented defaults
        self.temperature = config_dict.get("temperature", 0.7)
        self.max_tokens = config_dict.get("max_tokens", 1000)
        
    @classmethod
    def from_env(cls) -> "LLMConfig":
        """Load configuration from environment variables."""
        return cls({
            "model": os.environ["OPENAI_MODEL"],  # Required
            "api_key": os.environ["OPENAI_API_KEY"],  # Required
            "temperature": float(os.environ.get("OPENAI_TEMPERATURE", "0.7")),
            "max_tokens": int(os.environ.get("OPENAI_MAX_TOKENS", "1000"))
        })
```

#### **When Defaults Are Acceptable**
- **Startup/Initialization**: Setting defaults when loading configuration is fine
- **Optional Parameters**: Clearly optional features can have defaults
- **Development Convenience**: Development-only defaults are acceptable if documented

```python
# ✅ Good: Defaults at configuration loading time
def load_llm_config() -> Dict[str, Any]:
    return {
        "model": os.environ["OPENAI_MODEL"],  # Required
        "temperature": float(os.environ.get("OPENAI_TEMPERATURE", "0.7")),  # Optional
        "max_tokens": int(os.environ.get("OPENAI_MAX_TOKENS", "1000"))  # Optional
    }

# ✅ Good: Using the validated configuration
def make_llm_call(config: Dict[str, Any], prompt: str):
    # No defaults here - config should already be validated
    response = openai.chat.completions.create(
        model=config["model"],  # Will fail if not configured
        temperature=config["temperature"],  # Already has default from config loading
        messages=[{"role": "user", "content": prompt}]
    )
```

#### **JSON Response Format Control**
```python
# ✅ Good: Explicit JSON format control
def make_structured_call(config: Dict[str, Any], prompt: str):
    """Make LLM call expecting JSON response."""
    return openai.chat.completions.create(
        model=config["model"],
        temperature=config["temperature"],
        response_format={"type": "json_object"},  # Explicit JSON request
        messages=[
            {"role": "user", "content": f"Please respond in JSON format: {prompt}"}
        ]
    )

def make_conversation_call(config: Dict[str, Any], messages: List[Dict]):
    """Make regular conversation LLM call."""
    return openai.chat.completions.create(
        model=config["model"],
        temperature=config["temperature"],
        # No response_format - natural language response
        messages=messages
    )
```

### **CRITICAL: No Band-Aid Solutions**

#### **The Rule: Investigate Root Causes, Don't Mask Symptoms**
```python
# ❌ WRONG - Band-aid that masks the real problem
def process_config(config):
    max_attempts = getattr(config, 'max_attempts', 1) or 1  # Why is it None?
    
# ✅ CORRECT - Understand the data structure and access properly
def process_config(config):
    max_attempts = (
        config.reflection_config.max_reflection_attempts 
        if config.reflection_config 
        else 1
    )
```

#### **Why This Matters**
- **Hidden Bugs**: Band-aids hide the real issue, making debugging harder later
- **Technical Debt**: Workarounds accumulate and make code fragile
- **Production Issues**: Masked problems often resurface in unexpected ways
- **Code Quality**: Proper solutions make code more maintainable and reliable

#### **Investigation Process**
1. **Trace the Data Flow**: Where does the None value originate?
2. **Check Data Structures**: Are you accessing the right object/field?
3. **Validate Assumptions**: Is your understanding of the data model correct?
4. **Fix the Source**: Address the root cause, not the symptom

```python
# ❌ WRONG - Symptom masking
if value is None:
    value = default_value  # Why is it None in the first place?

# ✅ CORRECT - Root cause investigation
# 1. Check if the field exists in the right place
# 2. Verify the data structure matches expectations  
# 3. Fix the data access pattern
value = data.sub_config.field if data.sub_config else default_value
```

### Context Preservation

# Context Integration Prompt Patterns

## When to Use Context Integration Prompts
When adding capability outputs to conversation history, always frame them with appropriate context prompts rather than inserting raw content.

### ✅ Good - Proper Context Framing
```python
# Frame the content with context
framed_content = DEFAULT_PLANNING_CONTEXT_PROMPT.format(
    planning_content=planning_result
)
current_messages_for_turn.append({
    "role": MessageRole.SYSTEM.value,
    "content": framed_content
})
```

### ❌ Bad - Raw Content Dumping
```python
# Raw content without context
current_messages_for_turn.append({
    "role": MessageRole.SYSTEM.value,
    "content": planning_result  # Just "Generated Plan:\n1. Step..."
})
```

## Context Prompt Design Principles
1. **Clear Introduction**: State what the content is and why it's being provided
2. **Forward-Looking**: Indicate how the content will be used
3. **Professional Tone**: Match the assistant's communication style
4. **Consistent Format**: Use similar patterns across all capability types

## Available Context Prompts
- `DEFAULT_RETRIEVAL_CONTEXT_PROMPT`: "Here is relevant background knowledge I've retrieved..."
- `DEFAULT_PLANNING_CONTEXT_PROMPT`: "Here's a detailed plan I've developed..."
- `DEFAULT_REASONING_CONTEXT_PROMPT`: "Here's my step-by-step reasoning analysis..."
- `DEFAULT_REFLECTION_CONTEXT_PROMPT`: "I've reviewed my previous response..."

# Rich JSON Context Integration Patterns

## When to Use Rich JSON vs Formatted Strings
Always return rich JSON objects from capability tools and use context templates for formatting, rather than pre-formatting strings in tools.

### ✅ Good - Rich JSON with Context Templates
```python
# In capability tool - return structured data
result = {
    "plan_steps": ["Step 1", "Step 2", "Step 3"],
    "thoughts": "Analysis of the requirements...",
    "requires_plan": True
}
yield ToolResponse(name="planning", result=result, call_id=tool_call_id)

# In BaseAgent - use context template with formatting helpers
if isinstance(planning_result, dict) and planning_result.get("plan_steps"):
    formatted_steps = format_plan_steps(planning_result["plan_steps"])
    planning_content = DEFAULT_PLANNING_CONTEXT_PROMPT.format(
        thoughts=planning_result.get("thoughts", "Initial analysis completed"),
        step_count=len(planning_result["plan_steps"]),
        formatted_steps=formatted_steps
    )
```

### ❌ Bad - Pre-formatted Strings (Double Formatting)
```python
# In capability tool - losing data fidelity
content_lines = ["Generated Plan:\n"]
for i, step in enumerate(plan_steps, 1):
    content_lines.append(f"{i}. {step}")
context_content = "\n".join(content_lines)
yield ToolResponse(name="planning", result=context_content, call_id=tool_call_id)

# In BaseAgent - limited template flexibility  
planning_content = DEFAULT_PLANNING_CONTEXT_PROMPT.format(
    planning_content=planning_result  # Can only use pre-formatted string
)
```

## Context Template Design Principles

### **1. Professional Structure**
Templates should provide clear, structured context with headers and organization:
```
**Initial Assessment**: {thoughts}

**Action Plan** ({step_count} steps):
{formatted_steps}

I'll follow this systematic approach...
```

### **2. Rich Data Access**
Templates can access any field from the JSON object:
```python
# Access multiple fields for comprehensive context
context = TEMPLATE.format(
    source_count=result["source_count"],
    doc_count=result["doc_count"], 
    formatted_documents=format_documents(result["documents"]),
    total_found=result["total_found"]
)
```

### **3. Graceful Fallbacks**
Always provide fallbacks for missing data:
```python
if isinstance(result, dict) and result.get("plan_steps"):
    # Rich formatting with all data
    formatted_steps = format_plan_steps(result["plan_steps"])
    content = TEMPLATE.format(thoughts=result.get("thoughts", "Analysis completed"))
else:
    # Graceful fallback
    content = "Planning assessment completed - no specific plan required."
```

## Formatting Helper Function Patterns

### **Consistent List Formatting**
```python
def format_plan_steps(plan_steps: List[str]) -> str:
    """Format plan steps into a numbered list."""
    if not plan_steps:
        return "No specific steps needed."
    return "\n".join([f"{i}. {step}" for i, step in enumerate(plan_steps, 1)])

def format_key_insights(insights: List[str]) -> str:
    """Format key insights into a bulleted list."""
    if not insights:
        return "No specific insights identified."
    return "\n".join([f"• {insight}" for insight in insights])
```

### **Content Truncation with Context**
```python
def format_documents(documents: List[Dict], max_preview: int = 200) -> str:
    """Format document list with source attribution and truncation."""
    if not documents:
        return "No relevant documents found."
    
    formatted_docs = []
    for i, doc in enumerate(documents[:5], 1):  # Top 5 only
        content = doc.get("content", "")
        source = doc.get("source", "unknown")
        preview = content[:max_preview] + ("..." if len(content) > max_preview else "")
        formatted_docs.append(f"{i}. [{source}] {preview}")
    
    return "\n".join(formatted_docs)
```

## Integration Workflow

### **1. Tool Implementation**
```python
# Return rich structured data
yield ToolResponse(
    name="capability_name",
    result={
        "primary_data": primary_result,
        "metadata": {"confidence": 0.85, "source_count": 3},
        "structured_fields": ["field1", "field2"]
    },
    call_id=tool_call_id
)
```

### **2. BaseAgent Integration**  
```python
# Check for rich data structure
if isinstance(capability_result, dict) and capability_result.get("primary_data"):
    # Use formatting helpers with rich data
    formatted_data = format_helper_function(capability_result["primary_data"])
    context_content = CONTEXT_TEMPLATE.format(
        primary_field=formatted_data,
        metadata_field=capability_result.get("metadata", {}).get("confidence", 0.0)
    )
else:
    # Fallback for edge cases
    context_content = "Capability completed - no specific output generated."
```

### **3. Template Definition**
```python
CONTEXT_TEMPLATE = dedent("""\
Here's my {capability_name} analysis:

**Primary Analysis**:
{formatted_primary_data}

**Confidence Level**: {confidence_level}

This analysis will guide my approach...
""")
```

This pattern ensures **data fidelity**, **template flexibility**, and **professional presentation** while maintaining clean separation between data generation and presentation formatting.