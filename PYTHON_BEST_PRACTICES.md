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
Scan with bandit, safety; block secrets via git-secrets.

Enforce least privilege for API keys (rotate & store in AWS SSM/GCP Secret Mgr).

Validate external inputs (pydantic or attrs validators).

Keep third-party licenses documented; avoid copyleft in proprietary code.

14 CI/CD & Release
GitHub Actions: lint + type + test + build + docker-scan.

Semantic versioning; automate changelog with cz bump.

Blue/green deploy; feature flags for risky rollouts.

Auto-rollback on health-check failure; smoke tests after promote.

15 When to Reach for Non-Python Solutions
CPU-bound hot paths → vectorized pandas/NumPy, Cython, or offload to Rust/Go micro-service.

Heavy ETL → prefer SQL in-warehouse (Snowflake) over Python loops.

Front-end logic or UI state → keep in Vue/TypeScript, not Python.


Remember: “Simple is better than complex” (The Zen of Python). Default to the standard library, write for humans first, and optimize only after profiling proves the need.

“Go slow now to go fast later.” 

When Extensibility ≠ Over-Engineering
YAGNI still applies: abstract what varies now or soon; keep concrete the truly stable.

Prefer duplication over premature abstraction; extract only on third use.

Document intentional duplication in TODO footer so future devs know it’s deliberate.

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

