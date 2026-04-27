# AgentFlow Production Readiness Review

Fresh review started: 2026-04-25
Status: Phase 1 through Phase 3 review complete. Phase 4 approved scope plus follow-up review hardening implemented and verified; remaining items are listed below.

## Fresh-Start Note

The previous top-level `REVIEW.md` and `CHANGELOG-REVIEW.md` were deleted at the user's request. This file is a new synthesis from the current tree and fresh per-axis reports under `docs/review/`.

Phase 4 changes were applied after maintainer sign-off on the prioritized list. Several product files were already modified in the worktree before this review; this document does not claim ownership of those earlier changes.

## Executive Assessment

AgentFlow's product shape is credible: FastAPI API layer, database-per-tenant persistence, typed agent/tool events, shared tools and sub-agents, tenant-scoped PGVector RAG, SDK surface, and durable outbox are the right broad primitives for an agent harness.

The first remediation pass materially improves production readiness. The original launch blockers were boundary problems, not polish:

1. Streaming assistant text was not durable while it was visible to the client.
2. Tenant scope was ambient, split across multiple context systems, and could be partially set.
3. Several same-tenant ownership checks were missing or inconsistent.
4. Scheduler/background work had a startup-breaking import issue and weak claim/idempotency semantics.
5. The test runner and docs could not serve as a production-readiness gate.

Phase 4 addressed the highest-risk localized and medium structural slices: durable streamed assistant state, same-tenant ownership fixes, scheduler claiming, tenant-context hardening, KB lifecycle/search hardening, pytest-native quick gate, recursive tool discovery, and onboarding docs. A follow-up review pass then tightened edge cases in streaming persistence, LLM SSE capacity ordering, scheduler tenant context, settings tenant requirements, KB replacement safety, multi-KB timeouts, direct PGVector filter validation, Docker quick-start behavior, and CI runner delegation. Remaining work is narrower and should focus on explicit production policy decisions rather than broad cleanup.

## Phase 4 Remediation Status

| Area | Status | Notes |
|---|---|---|
| uv/tooling | Done | Local `uv` is 0.11.7; `pyproject.toml`, `Dockerfile`, and README references are aligned. |
| Durable streaming state | Done | Added durable assistant stream states, unique stream part IDs, terminal fallback behavior, timeline partial metadata, and tests. |
| Tenant hardening | Partially done | Removed the highest-risk singleton/ambient mismatches and fail-closed settings reads/writes without tenant; a full unified `TenantScope` primitive remains a structural follow-up. |
| Ownership/API safety | Partially done | Batch, attachment, settings, LLM config update, and LLM SSE capacity issues fixed; admin/public route policy still needs a product decision. |
| Scheduler | Partially done | Worker import/session issue, atomic due-job claim, and worker tenant context fixed; retry policy and tenant inventory remain open. |
| KB/RAG | Partially done | Safer force-rebuilt replace/remove lifecycle, ambiguous removal guards, source-path cleanup, search timeout, and filter hardening landed; shared retrieval-service/auth policy remains open. |
| Test gate/docs | Done | Quick profile is pytest-native and passing; CI profile delegates to the CI shell gate; docs now describe real DB/auth/Docker expectations. |
| Discovery/runtime bloat | Partially done | Tool discovery is recursive/fail-loud and planning/reflection DTO exposure was trimmed; explicit extension manifest remains optional future work. |
| Large-file splitting | Deferred | Left untouched per user direction. |

## Architecture Map

### Runtime Entry And API Layer

- `main.py` is a thin shim that exposes `app.asgi:app`.
- `app/asgi.py` constructs the FastAPI app, middleware, exception handler, and router mounts.
- Customer-facing routers are mounted once under `/api/v1`.
- Fixed exceptions remain outside `/api/v1`: `/internal/*`, Vapi paths, and root health probes.
- Endpoint modules currently mix transport, auth checks, orchestration, persistence calls, and response shaping in several large files, especially `app/endpoints/execution.py`, `app/endpoints/llm.py`, `app/endpoints/conversations.py`, `app/endpoints/artifacts.py`, and KB endpoints.

### Startup And Discovery

- `app/lifespan.py` owns startup/shutdown, worker mode, LLM prewarm, and worker loops.
- `framework/bootstrap/startup.py` performs tenant-agnostic initialization first, then tenant bootstrap.
- Agents are registered explicitly in `agents/__init__.py`.
- Tools, prompt blocks, artifacts, skills, entity resolvers, result summarizers, and system KBs rely heavily on import-time registration side effects.
- Content extension folders are discovered from framework roots and optional customer paths.

### Tenant And Storage Boundaries

- The intended isolation model is database-per-tenant.
- DB routing uses `framework.database.connection._current_tenant`.
- Tool/runtime context uses `framework.context.tool_context.current_tenant_id` plus user/bearer/context allowlists.
- Tenant DB engines are cached per tenant.
- PGVector refuses to construct without tenant context or explicit DSN.
- S3 buckets are tenant-specific.
- Several caches are explicitly tenant-keyed, but consistency and invalidation policy varies by cache.

### Chat Request Lifecycle

1. Auth resolves user or machine principal and sets tenant context.
2. `POST /api/v1/agent/{id}/chat` runs request de-dup keyed by tenant/conversation/message.
3. Endpoint prepares conversation, history, attachments, context refs, KB search, prompt blocks, archival memory, user profile, and prompt configs.
4. User message is persisted, but current code treats persistence failure as best effort.
5. `Agent.run()` starts a root `Executable` stream.
6. `create_sse_response()` serializes typed `Event` objects over SSE and handles disconnect/cancel/timeout.
7. `Agent._do()` drives LLM turns, tools, sub-agents, and final assistant persistence.
8. Visible root assistant text now checkpoints to a durable assistant row while streaming, then transitions to completed/partial-failure/cancelled state.

### Agent Execution Model

- `Executable.run()` wraps agents and tools with execution context, call hierarchy, event sequencing, cancellation, metrics, tracing, and generic error handling.
- `Agent._do()` owns prompt/context setup, chat loop, planning/reflection phases, tool turn handling, final persistence, and execution metrics.
- `ToolExecutor` owns concurrent tool/sub-agent dispatch, event multiplexing, execution part persistence, tool result repair, non-blocking jobs, and LLM-history mutation.
- Sub-agents are registered in the tool manager with `ExecutionType.SUB_AGENT` and are invoked through the same tool-call pathway.

### RAG And Knowledge Bases

- KB definitions live in tenant DB rows and load into `KnowledgeBase` instances.
- `KnowledgeBase.search()` delegates to `SearchOrchestrator`.
- `SearchOrchestrator` performs query rewriting/expansion, embedding, vector search, result processing, MMR, rerank, and formatting.
- PGVector is the real backend and owns schema, document CRUD, hybrid SQL, keyword search, semantic search, metadata filters, and connection pooling.
- Chat pre-retrieval, KB API routes, and the retrieval tool use overlapping but not identical search paths.

### External Dependencies

- FastAPI/Starlette for HTTP and SSE.
- SQLAlchemy/Alembic/PostgreSQL for tenant DBs.
- PGVector/PostgreSQL full-text search for RAG.
- Redis for request de-dup, shared cache, budgets, and LiteLLM cache paths.
- LiteLLM plus provider SDKs for model calls.
- Auth0/JWT for user and machine auth.
- S3/AWS services for files and secrets.
- Datadog/ddtrace for observability.
- Vapi webhook/call surfaces.

## Core Primitive Assessment

| Primitive | Verdict | Main Issue |
|---|---|---|
| Database-per-tenant | Keep | Correct coarse boundary, but ambient context is split and partial. |
| ContextVar tenant routing | Reshape | Needs one `TenantScope` / request scope primitive that sets and resets DB, tool, user, bearer, request cache, and observability together. |
| `Executable` + typed events | Keep but slim | Correct lifecycle center, but too broad for both agents and tools. |
| SSE adapter | Keep | Good transport primitive; durable assistant state now lives below SSE rather than inside transport code. |
| Persistence outbox | Keep | Strong primitive after a logical write intent exists; streaming partials now also have explicit assistant state. |
| `Agent` | Keep but split | The base class owns too many concerns and should not keep absorbing execution behavior. |
| `ToolExecutor` | Keep but split | Correct coordinator, too many responsibilities in one class. |
| Tool/sub-agent unified registry | Keep | Good abstraction; sub-agent input/persistence details need fixes. |
| Import-time discovery | Keep but constrain | Recursive fail-loud discovery is now shared for tools; explicit manifest remains the safer long-term extension boundary. |
| `KnowledgeBase` + `SearchOrchestrator` + PGVector | Keep | Good layers, but KB lifecycle/update semantics and public search contract need simplification. |
| Shared caching | Reshape | Needs named consistency policies and central Redis namespace/client ownership. |
| Unified custom test runner | Replaced | The wrapper now delegates to pytest profiles; system/eval/live gates still need CI policy. |

## Launch Blockers And Current Status

### P0 - Durable Streaming State

Original finding: visible assistant tokens were emitted before they were durably persisted. If model streaming failed, timed out, the client disconnected, or cancellation landed mid-stream, the database could contain only a generic error/cancel row or nothing matching the text the user saw.

Phase 4 status: implemented. Root visible assistant streams now create a durable assistant text row on first visible delta, checkpoint partial content, complete successfully without duplicate text rows, and mark partial failures/cancellations explicitly. A follow-up pass also made stream part IDs unique per visible segment, kept no-token terminal failures on the generic assistant fallback path instead of writing empty partial rows, and exposes partial stream state in timeline metadata.

- `streaming`
- `completed`
- `failed_partial`
- `cancelled_partial`

Remaining risk: reflection-buffered drafts and sub-agent-internal streams are not exposed as durable visible assistant output; that matches the current product behavior, but should be revisited if those streams become first-class UI surfaces.

Relevant reports:

- `docs/review/streaming.md`
- `docs/review/flows/01-chat-streaming.md`
- `docs/review/flows/02-stream-failures-and-tool-errors.md`

### P0 - Tenant Scope Is Too Implicit

Original finding: database routing and tool/runtime context use separate ambient context systems. Request paths often set both indirectly, but background paths and helpers can set one without the other. Confirmed high-risk instances:

- `SettingsService` stores the first tenant DB handle in a global service and can read/write the wrong tenant on cache miss.
- Vapi call state is process-global and keyed only by call ID / phone number.
- Data analysis tools use shared local DuckDB/workspace storage without tenant roots.
- Attachment helpers set tenant context directly without reset.
- Tenant LLM key resolution accepts an explicit tenant while reading ambient DB context.

Phase 4 status: partially implemented. `SettingsService` no longer pins a tenant DB handle, fails closed without an active tenant, `tenant_context()` restores safely with ContextVar tokens, attachment ingestion uses scoped tenant context, scheduler polling runs inside tenant scope, and tenant LLM reads/writes use explicit tenant DB context.

Remaining risk: Vapi call state and data-analysis tool workspace isolation were intentionally deferred; a full unified request/tenant scope primitive is still recommended before broad external use.

Relevant reports:

- `docs/review/tenancy.md`
- `docs/review/flows/05-concurrency-and-tenant-isolation.md`

### P0 - Same-Tenant Ownership Gaps

Original finding: database-per-tenant prevents cross-tenant leaks, but same-tenant user/resource boundaries were inconsistent:

- Batch status/output reads are authenticated but not owner-checked.
- Universal attachment upload verifies conversation existence but not caller ownership.
- Direct multi-KB search loads tenant KBs but does not enforce agent/resource assignment.
- Admin budget/usage routes are URL-scoped as admin but currently user-auth scoped.

Phase 4 status: partially implemented. Batch status/output/cancel now share fail-closed owner checks, universal attachment upload checks conversation ownership, settings response identity fields match the DTO, `/llm/chat` acquires SSE capacity before opening provider streams, and LLM config model preference updates go through a tenant-scoped service method instead of detached ORM mutation.

Remaining risk: direct KB search scope and admin route semantics still need an explicit policy decision.

Relevant reports:

- `docs/review/api.md`
- `docs/review/correctness.md`
- `docs/review/flows/04-rag-query.md`

### P0 - Scheduler And Background Work

Original finding: the scheduled-job worker imported `get_async_session` from `framework.database.connection`, but that helper did not exist. The scheduler also read due jobs without an atomic claim and keyed executions by wall-clock minute instead of the scheduled occurrence.

Phase 4 status: partially implemented. Added the missing session helper, row-level `FOR UPDATE SKIP LOCKED` claiming, execution keys derived from the claimed scheduled occurrence, tenant-scoped scheduler polling, and tests for scheduler behavior.

Remaining risk: retry/advance behavior still needs a production policy by job kind, and worker-only deployments still need explicit tenant inventory validation.

Relevant reports:

- `docs/review/correctness.md`
- `docs/review/tenancy.md`
- `docs/review/flows/06-background-auth-and-scheduler.md`

### P0 - Test Gate

Original finding: the repo has many useful tests, but the previous custom runner discovered only 20 of 277 test files in the auditor's probe and should not be the production-readiness gate. The tree also contained stale testing docs and weak lifecycle coverage around the highest-risk paths.

Phase 4 status: implemented for the approved scope. The unified runner is now a thin pytest profile wrapper, quick profile collection sees 1371 tests, the quick gate passes, and new focused tests cover durable streaming, scheduler claims, tenant context restoration, ownership checks, KB lifecycle/search hardening, and recursive discovery.

Remaining risk: system/eval/live gates should still be wired into CI according to deployment appetite.

Relevant report:

- `docs/review/tests.md`

## Remaining P1 Before External Deployment

- Add per-chunk model stream timeout, not just stream-open timeout.
- Add end-to-end search latency/cost budgets across query processing, embedding, vector search, rerank, and multi-KB fan-out.
- Decide whether public KB search is user-wide/admin or agent-scoped.
- Consolidate duplicate conversation routes or explicitly support both.
- Decide whether direct `/api/v1/llm/*` routes are a customer-facing product API.
- Clarify admin route authorization semantics.
- Tenant-scope or remove Vapi call state and data-analysis local workspace behavior before those surfaces are customer-facing.
- Add system/eval/live CI gates once deployment environment assumptions are finalized.

## Representative Flow Traces

| Flow | Report | Key Finding |
|---|---|---|
| First chat to streaming response | `docs/review/flows/01-chat-streaming.md` | Endpoint owns too much orchestration; user-message persistence is best effort despite comments claiming a guarantee. |
| Stream interrupted by model/tool failure | `docs/review/flows/02-stream-failures-and-tool-errors.md` | Partial model text can be lost; recoverable tool errors can look terminal. |
| Long-running tool and sub-agent flow | `docs/review/flows/03-tool-and-subagent-execution.md` | Sub-agent receives raw JSON args instead of delegated query; sub-agent start persistence can fail while execution continues. |
| RAG hybrid search | `docs/review/flows/04-rag-query.md` | Chat hides explicit RAG outages; API/tool/chat search paths disagree on auth and failure mode. |
| Concurrency and tenant isolation | `docs/review/flows/05-concurrency-and-tenant-isolation.md` | Tenant context hygiene is mostly task-local safe, but background inheritance and direct setters are fragile. |
| Background auth and scheduler | `docs/review/flows/06-background-auth-and-scheduler.md` | Machine-auth boundary is good; scheduled-job worker import and claim semantics need correction. |

## Phase 2 Deep-Dive Map

| Area | Report | Highest-Leverage Finding |
|---|---|---|
| API surface | `docs/review/api.md` | Ownership/auth policy should be explicit at router/service boundaries. |
| Code quality / AI smells | `docs/review/quality.md` | Delete duplicate conversation API surface and stop silent production degradation. |
| Duplication | `docs/review/duplication.md` | Tool discovery and KB search have parallel implementations that should collapse. |
| Over-engineering | `docs/review/overengineering.md` | Import-time discovery and KB search expose too much hidden/future behavior. |
| Correctness | `docs/review/correctness.md` | Attachment ownership and scheduler idempotency are concrete bugs. |
| Tenancy | `docs/review/tenancy.md` | Unified tenant scope is the missing primitive. |
| Streaming | `docs/review/streaming.md` | Durable assistant partial state is the top launch blocker. |
| Caching/latency | `docs/review/caching.md` | Cache policies and Redis ownership need names and consistency guarantees. |
| Developer onboarding | `docs/review/onboarding.md` | First-run docs describe a runtime mode that no longer exists for real agent calls. |
| Tests | `docs/review/tests.md` | Custom runner should be replaced; production gate must exercise real lifecycles. |
| KB/RAG | `docs/review/kb.md` | KB document lifecycle and search budget need production hardening. |

## Proposed Refactor Candidates, Ranked

### 1. Durable Chat Turn / Assistant Message State

Impact: highest.
Type: structural.
Status: implemented for visible root assistant streams.
Why: fixes streaming partial persistence, disconnect recovery, terminal error consistency, and history reconstruction.

Proposed shape:

- Begin one durable assistant state before visible assistant deltas.
- Append/checkpoint deltas idempotently.
- Mark complete/failed/cancelled explicitly.
- Let SSE and timeline read/project that state.
- Keep outbox for at-least-once application where appropriate.

### 2. Unified Tenant/Request Scope

Impact: highest.
Type: structural.
Status: partially implemented via targeted tenant-hardening fixes; full primitive deferred.
Why: closes tenant context split, DB-handle singleton risk, background context bleed, BYOK mismatch, cache key ambiguity, and observability attribution gaps.

Proposed shape:

- One async context manager for request/worker/webhook execution.
- Sets DB tenant, tool tenant, user/principal, bearer token, request cache, usage/LLM context, and trace/log tags.
- Resets everything with tokens.
- Production DB access fails closed when no tenant scope exists.

### 3. Ownership And API Policy Cleanup

Impact: high.
Type: mixed.
Status: localized ownership fixes implemented; route-class/admin policy remains open.
Why: several same-tenant leaks can be fixed locally, but admin/public/internal route semantics need a policy decision.

Localized fixes completed:

- Batch status/output owner check.
- Universal attachment conversation ownership check.
- Settings response DTO mismatch.
- Direct LLM SSE slot acquisition/centralization.

Structural follow-up:

- Router constructors or dependencies for public, user, admin, machine, and webhook route classes.

### 4. Scheduler Claim And Worker Tenant Inventory

Impact: high.
Type: structural.
Status: scheduler session/import and atomic claim implemented; retry semantics and tenant inventory remain open.
Why: current worker can fail at startup and claim logic is too weak for replicas.

Proposed shape:

- Use the actual tenant DB session factory.
- Claim rows atomically with `FOR UPDATE SKIP LOCKED` or update-returning semantics.
- Key executions by `(job_id, scheduled_for)`, not wall-clock minute.
- Define retry/advance behavior by job kind.
- Require explicit tenant inventory for worker-only production.

### 5. KB Lifecycle And Retrieval Service

Impact: high.
Type: mixed.
Status: lifecycle/search hardening implemented; shared retrieval-service boundary remains open.
Why: stale chunks, upload split-brain, silent RAG failures, and duplicated search paths affect user trust.

Proposed shape:

- Shared retrieval service for chat enrichment, retrieval tool, and KB API.
- Explicit failure modes: `strict` for selected KBs, `best_effort` for ambient context.
- Document membership based on vector DB/S3 source of truth, not stale `source_paths`.
- Top-level search budget with per-stage metrics.

### 6. Test Gate Replacement

Impact: high.
Type: structural.
Status: implemented for quick/unit/contract gate; system/eval/live gates remain deployment work.
Why: current test suite cannot prove production readiness.

Proposed shape:

- Pytest-native gates: unit, contract, integration, system, eval.
- Required integration scenarios for streaming lifecycle, tenant isolation, RAG, tools, failure injection, and concurrency.
- Quarantine live scripts and delete generated bytecode/test artifacts.

### 7. Extension Discovery Simplification

Impact: medium-high.
Type: structural.
Status: recursive fail-loud tool discovery implemented; explicit checked manifest deferred.
Why: import-time side effects are now a product architecture and are hard to reason about.

Options:

- Explicit checked manifest for code extensions, plus inert filesystem discovery for markdown content.
- Or one recursive fail-loud discovery primitive with deterministic ordering and no manual package imports.

### 8. LLM Service Split

Impact: medium-high.
Type: structural.
Status: deferred per user direction to leave broad file-splitting work alone.
Why: `LiteLLMService` combines provider adaptation, budget, Redis, observability, cache policy, Responses API, chat completions, streaming, and batch behavior.

Suggested modules:

- Provider/request normalization.
- Streaming event adaptation.
- Budget enforcement.
- Observability wrapper.
- Batch provider calls.

### 9. Cache Policy Consolidation

Impact: medium.
Type: structural.
Status: partially addressed through tenant/cache hardening and KB timeout work; broad cache taxonomy remains open.
Why: cache keys and consistency semantics are too implicit.

Proposed shape:

- Named cache classes: durable refs, distributed locks/counters, stale-for-TTL shared values, process memoization, provider cache.
- Central Redis client and namespace policy.
- Versioned invalidation for prompt catalog blocks or explicit stale-for-TTL sign-off.

### 10. Documentation And Onboarding Refresh

Impact: medium.
Type: localized plus documentation ownership decision.
Status: implemented for approved onboarding scope.

Completed or updated in approved scope:

- Correct README quick start.
- Correct `.env.sample` first-run guidance.
- Normalize `/api/v1` route vocabulary.
- Clarify server vs SDK directories.
- Replace stale test docs.

Still useful before handoff:

- Add short operational recipes for streaming, RAG, tools, and tenant config.

## Localized Cleanup Status

Completed:

- Fix batch status/output owner checks.
- Fix universal attachment conversation ownership.
- Fix direct LLM SSE slot accounting.
- Fix settings response field mismatch.
- Add endpoint-level KB search timeout and include KB init inside multi-KB timeout.
- Make KB replacement safer by forcing replacement rebuilds and deleting old vector docs only after replacement build succeeds.
- Reject ambiguous KB document-removal aliases, including mixed indexed/source-path duplicates, and keep exact source-path removals exact-only.
- Avoid broad basename deletes when multiple KB documents share a filename.
- Reject unknown metadata filter operators and bound filter depth/list lengths.
- Delegate CI profile to `scripts/run_ci_tests.sh`.
- Fix Docker `make dev-db`/README port guidance.

Still open:

- Fix remaining EnhancedLogger positional formatting violations if any remain after full lint/runtime sweeps.
- Add model-stream per-chunk timeout.
- Paginate S3 KB listings if customer corpora can exceed current list sizes.
- Add result-cache metrics.

## Open Decisions

1. Should AgentFlow launch with durable partial assistant messages as a required contract? Decision implemented for visible root assistant streams.
2. Should production DB access fail closed without an explicit tenant scope? Recommendation remains yes; partial hardening landed.
3. Are Vapi call state and data-analysis DuckDB tools in production scope for this customer? Recommendation: remove or tenant-scope before launch.
4. Are `/api/v1/llm/*` direct routes external product API, internal only, or removable? Recommendation: hide or delete unless a customer need exists.
5. Are `/api/v1/admin/*` routes tenant-admin only or any authenticated user? Recommendation: require tenant-admin semantics or rename.
6. Is KB search user-wide/admin or agent/resource-scoped? Recommendation: enforce explicit authorization per route.
7. Should planning/reflection remain generic runtime toggles? Generic DTO exposure was trimmed; runtime internals remain for existing workflows.
8. Should customer code extension loading be supported at launch? Recommendation: markdown/content extensions yes; arbitrary Python import extensions only with explicit manifest.
9. Should the custom unified test runner remain in CI? Decision implemented: pytest profiles are now the source of truth.

## Tooling Notes

- Local `uv` on PATH is 0.11.7.
- `pyproject.toml`, `Dockerfile`, and README now require/reference `uv` 0.11.7.
- `uv lock --check` passes.
- Quick test profile passes: 1385 passed, 1 skipped.

## Phase 4 Status

Approved scope complete.

Implemented in small, tested slices: durable assistant message state, targeted tenant hardening, ownership/API fixes, scheduler claim/session/tenant-context fixes, KB lifecycle/search hardening, pytest-native quick gate, CI runner delegation, onboarding documentation, recursive tool discovery, and planning/reflection DTO trim.

Deferred by design: broad large-file splitting, full unified request-scope primitive, Vapi/data-analysis tenant isolation, admin/public KB authorization policy, model-stream per-chunk timeout, and full system/eval/live CI gates.
