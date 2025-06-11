Python Best Practices — Quick-Reference Guide
For the agentic AI platform (Python 3.11, Vue 3, TS).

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

Avoid “clever” comprehensions; split into named helpers when logic > 1-liner.

4 Error Handling
EAFP > LBYL: try/except around the smallest failing block.

Raise custom domain exceptions (e.g. SalesforceAuthError).

Chain errors with raise … from exc to keep traceback.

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

Every PR > ~50 LOC must update docs or explicitly mark “docs-n/a”.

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

Prefer iterative delivery (vertical slices) over “big bang”.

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


Remember: “Simple is better than complex” (The Zen of Python). Default to the standard library, write for humans first, and optimize only after profiling proves the need.

“Go slow now to go fast later.” 

When Extensibility ≠ Over-Engineering
YAGNI still applies: abstract what varies now or soon; keep concrete the truly stable.

Prefer duplication over premature abstraction; extract only on third use.

Document intentional duplication in TODO footer so future devs know it’s deliberate.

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
Tiny Protocol / ABC per capability (e.g., class IssueTracker(Protocol): …).

JSON Schema / Pydantic models for every payload → version them (SemVer).

Adopt OpenAPI for service boundaries; generate stubs/types for TS, Python, and docs in one shot.

Architect for Plug-Ins, not One-Offs
Ports & Adapters (Hexagonal) – Everything outside the core (APIs, DB, UI) is an adapter behind an agreed port.

Python entry-points or importlib.metadata: auto-discover new connectors without touching the core.

Config-over-Code – Drive connector choice via YAML/env, never with if source == … branches.


Pythonic Idioms & Clarity

Embrace the Zen of Python: “Explicit is better than implicit,” “Flat is better than nested.”

Context Managers & Resource Safety: use with for files, locks, DB transactions, temp dirs—even your own objects (__enter__/__exit__).

EAFP & Sentinel Defaults: prefer try/except over if None checks, and use a unique object (_sentinel = object()) instead of None for keyword defaults.

Kw-only Arguments for Evolution: make new flags keyword-only (def fn(a, b, *, new_flag=False)) so you can add parameters later without breaking callers.

Idiomatic Looping: prefer enumerate, zip, itertools and comprehensions for readability; avoid C-style indexing.

API Design & Contract Stability

Protocols & ABCs First: define your “what” as a Protocol/abstract base class before writing implementations.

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
• Use `async_timeout.timeout()` (or async-pg’s pattern) rather than handwritten timers.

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