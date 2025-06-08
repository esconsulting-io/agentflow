Python Best Practices — Quick-Reference Guide
For the agentic AI platform (Python 3.11, Vue 3, TS). Share with Cursor & the whole team.

1 Project & Dependency Hygiene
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

### 5.1 The Async Generator `return` Trap (A Common Pitfall)
An `async def` function becomes an async generator the moment a `yield` statement is added anywhere in its body. This has a critical side effect: all `return` statements that return a value (e.g., `return my_value`) become a `SyntaxError`. This is a frequent source of bugs during refactoring.

**Bad (Broken) Example:**
```python
async def process_data(stream: bool):
    if not stream:
        # This becomes a SyntaxError once the 'yield' is added below
        return {"status": "completed"}

    for i in range(3):
        yield f"Chunk {i}"
```

**Correct Pattern:**
Any function that `yield`s must be treated as a generator in all code paths. Non-streaming paths must also `yield` their "return" value.

```python
async def process_data(stream: bool):
    if not stream:
        yield {"status": "completed"}
        return # Use a bare return after yielding the single value

    for i in range(3):
        yield f"Chunk {i}"
    # A bare return is optional at the end of a generator
```

**Rules of Thumb:**
1.  **Audit on `yield`**: If you add a `yield` to an existing `async def` function, you **must** search for and refactor every `return <value>` statement in that function.
2.  **Convert, Don't Mix**: Convert `return my_value` to `yield my_value` followed by a bare `return`.
3.  **Caller Beware**: The caller of a function that might `yield` must always be prepared to iterate over it (e.g., with `async for`), even if it only expects a single value.

### 5.2 `await` vs. `async for`: The Consumption Trap
This is the inverse of the previous trap. The caller of an `async def` function must know whether it returns a single value (a coroutine) or a stream of values (an async generator).

-   `await` is for coroutines.
-   `async for` is for async generators.

Using `await` on a function that returns an async generator will cause a `TypeError: object async_generator can't be used in 'await' expression`.

**Function Definitions:**
```python
# This is a coroutine; you await it.
async def get_single_value():
    return "final value"

# This is an async generator; you iterate over it.
async def get_stream_of_values():
    yield "first"
    yield "second"
```

**Bad (Broken) Consumption:**
```python
# This will raise a TypeError because get_stream_of_values() returns a generator
result = await get_stream_of_values() 
```

**Correct Consumption:**
```python
# Correctly await the coroutine
single_result = await get_single_value()

# Correctly iterate over the async generator
async for stream_item in get_stream_of_values():
    print(stream_item)
```

**Rule of Thumb:**
-   **Check the source**: Before calling an `async def` function, check its implementation. If it contains `yield`, you **must** use `async for` to consume its results. If it does not, you **must** use `await`.
-   **Consistent Naming**: Consider adopting a naming convention, such as suffixing generator functions with `_stream` (e.g., `get_data_stream`), to make the consumption pattern obvious to the caller.

6 Performance & Memory
Measure first (cProfile, py-instrument, memray).

Prefer built-ins/itertools over manual loops.

Use generators & lazy evaluation for large datasets.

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

Drop breakpoint() (built-in PDB) or ipdb for interactive trace.

Add temporary logging over prints; keep it when it adds long-term value. Remove temporary logging after fix.

10 Documentation & Knowledge Sharing
Architecture Decision Records (ADR) for every non-obvious choice.

High-level diagrams (Diagrams-as-Code, e.g. diagrams lib).

Keep /docs in repo; auto-build with MkDocs Material on merge.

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
Scan with bandit, safety; block secrets via git-secrets.

Enforce least privilege for API keys (rotate & store in AWS SSM/GCP Secret Mgr).

Validate external inputs (pydantic or attrs validators).

Keep third-party licenses documented; avoid copyleft in proprietary code.

14 CI/CD & Release
GitHub Actions: lint + type + test + build + docker-scan.

Semantic versioning; automate changelog with cz bump.

Blue/green deploy; feature flags for risky rollouts.

Auto-rollback on health-check failure; smoke tests after promote.

15 Tool Progress Streaming Best Practices
### 15.1 Core Principles
Use ToolProgress helpers for long-running tools (>2 seconds) to provide user visibility.

Keep progress phases meaningful and user-friendly ("Planning", "Search 1", "Analysis").

Include relevant metadata (duration, counts, quality scores) for transparency.

### 15.2 Basic Implementation Pattern
```python
from framework.tool_streaming import ToolProgress

@tool("Long running tool with progress")
async def analyze_data(data: str, emit_chunk) -> str:
    """Analyze data with progress streaming."""
    
    # Phase 1: Validation
    yield ToolProgress.start("validation", "Validating input data...")
    # ... validation logic ...
    yield ToolProgress.complete("validation", "Data validated", 1200)
    
    # Phase 2: Processing  
    yield ToolProgress.start("processing", "Processing data...")
    # ... processing logic ...
    yield ToolProgress.complete("processing", "Processing complete", 5400)
    
    # Return final result
    yield "Analysis complete with insights..."
```

### 15.3 Iterative Tool Patterns
```python
from framework.tool_streaming import ToolProgress

@tool("Research tool with iterative progress")
async def research_topic(query: str, emit_chunk) -> str:
    """Research a topic with iterative progress."""
    
    # Planning phase
    yield ToolProgress.start("planning", "Analyzing research question...")
    # ... planning logic ...
    yield ToolProgress.complete("planning", "Strategy developed", 2100)
    
    # Iterative search phases
    for i in range(3):
        yield ToolProgress.iteration("search", i+1, 3, f"Searching: {search_queries[i]}", "started")
        # ... search logic ...
        yield ToolProgress.iteration("search", i+1, 3, f"Found {results_count} results", "completed")
    
    # Final synthesis
    yield ToolProgress.start("synthesis", "Compiling comprehensive report")
    # ... synthesis logic ...
    yield ToolProgress.complete("synthesis", "Research complete", 3800)
    
    yield final_report
```

### 15.4 Error Handling in Progress
```python
@tool("Tool with error handling")
async def process_with_errors(data: str, emit_chunk) -> str:
    """Tool demonstrating progress error handling."""
    
    yield ToolProgress.start("validation", "Validating data format...")
    
    try:
        # ... validation logic ...
        yield ToolProgress.complete("validation", "Validation successful", 800)
    except ValidationError as e:
        yield ToolProgress.fail("validation", "Validation failed", str(e), {
            "error_type": "validation_error",
            "invalid_fields": ["format", "encoding"]
        })
        yield f"Error: {e}"
        return
    
    # Continue with next phases...
```

### 15.5 Metadata Best Practices
```python
# Rich metadata examples
yield ToolProgress.complete("search", "Search complete", 4200, {
    "results_count": 15,
    "query_complexity": "high", 
    "sources": ["academic", "web", "news"]
})

yield ToolProgress.iteration("analysis", 2, 5, "Processing batch 2", "active", {
    "batch_size": 100,
    "progress_percentage": 40,
    "estimated_remaining_ms": 8000
})
```

### 15.6 Avoiding Common Pitfalls
❌ **Don't**: Create too many granular phases (overwhelming)
✅ **Do**: Use 3-7 meaningful phases that represent major work

❌ **Don't**: Emit progress for instant operations (<1 second)  
✅ **Do**: Reserve for operations users need visibility into

❌ **Don't**: Use technical phase names ("parse_json", "validate_schema")
✅ **Do**: Use user-friendly names ("Analyzing Data", "Validating Input")

❌ **Don't**: Forget to complete phases that were started
✅ **Do**: Always pair start() with complete() or fail()

### 15.7 Testing Progress Streaming
```python
# Test progress phases are emitted correctly
async def test_tool_progress():
    progress_chunks = []
    
    async def capture_progress(chunk):
        if hasattr(chunk, 'type') and chunk.type == 'tool_progress':
            progress_chunks.append(chunk)
    
    async for result in my_tool("test_data", capture_progress):
        pass
    
    assert len(progress_chunks) >= 2  # At least start and complete
    assert progress_chunks[0].status == "started"
    assert progress_chunks[-1].status == "completed"
```

### 15.8 Quick Reference: ToolProgress API
```python
from framework.tool_streaming import ToolProgress

# Basic phase management
ToolProgress.start(phase, message, metadata=None)
ToolProgress.update(phase, message, metadata=None) 
ToolProgress.complete(phase, message, duration_ms=None, metadata=None)
ToolProgress.fail(phase, message, error=None, metadata=None)

# Iterative phases (for loops, multi-step processes)
ToolProgress.iteration(phase_base, iteration, total, message, status="started", metadata=None)

# Common usage patterns
ToolProgress.start("planning", "Analyzing requirements...")
ToolProgress.complete("planning", "Strategy developed", 2100)
ToolProgress.start("processing", "Processing data...")
ToolProgress.complete("processing", "Processing complete", 5400)
ToolProgress.iteration("search", 1, 3, "Searching: query 1", "started")
ToolProgress.iteration("search", 1, 3, "Found 15 results", "completed")
```

16 When to Reach for Non-Python Solutions
CPU-bound hot paths → vectorized pandas/NumPy, Cython, or offload to Rust/Go micro-service.

Heavy ETL → prefer SQL in-warehouse (Snowflake) over Python loops.

Front-end logic or UI state → keep in Vue/TypeScript, not Python.


Remember: "Simple is better than complex" (The Zen of Python). Default to the standard library, write for humans first, and optimize only after profiling proves the need.

"Go slow now to go fast later." 

When Extensibility ≠ Over-Engineering
YAGNI still applies: abstract what varies now or soon; keep concrete the truly stable.

Prefer duplication over premature abstraction; extract only on third use.

Document intentional duplication in TODO footer so future devs know it's deliberate.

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

