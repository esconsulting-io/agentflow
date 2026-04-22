# AgentFlow Production-Readiness Review

**Branch:** `review/prod-readiness-2026-04-22`
**Base:** `dev` (at `e81b70e4` — post Simplify round 2)
**Scope:** Full codebase review ahead of first external deployment (paid consulting engagement).
**Status:** Phase 1 complete — awaiting sign-off before Phase 2 deep-dives.

---

## 1. Executive summary

AgentFlow is a competently built, feature-rich agent framework. It isn't in a
"rewrite from scratch" state — most of the architectural choices are
defensible and the last two simplification rounds visibly tightened things.
But it has **the shape of a codebase that grew fast under one-engineer
velocity**: a handful of god files, a test suite that optimises for passing
over catching, and persistence patterns that quietly trade safety for latency
in ways we do *not* want to discover at a customer.

There are no strategic missteps big enough to pause and rewrite a subsystem.
The primitives (Agent / Tool / PromptBlock / Skill / Artifact / KB) are the
right ones, boundaries mostly fall in the right places, and multi-tenant
isolation rests on a clean database-per-tenant contract that is
cryptographically bound to the Auth0 JWT. The spots where that breaks down
are the spots where the contract is enforced outside the DB layer
(in-process caches, fire-and-forget writes, background workers) — and those
are fixable individually without reshaping the system.

The single most important cluster of issues is **durability of writes
produced during streaming**. Tool-completion rows, pre-tool agent text, and
reasoning segments are all written via `fire_and_forget`, which means a DB
hiccup, an OOM kill, or an un-graceful rolling deploy can leave a
conversation with an in-memory "tool finished" view but a persistent "tool
still running" row — or a user who read streamed text that the DB never
captured. Fix that first. Everything else is worth addressing but stays
correct under load.

---

## 2. Architectural assessment

### 2.1 Primitives — are they the right ones?

| Primitive | Verdict | Notes |
|---|---|---|
| `Agent` / `SubAgent` | **Right concept, awkward shape** | `SubAgent` inherits `Agent`, is registered via a *fake* `Tool` wrapper (`register_sub_agent` in `framework/agents/agent.py`), and is then dispatched by string-matching the tool name in `ToolExecutor`. Works today; one refactor away from breakage. |
| `Tool` | **Right** | Clean decorator, sensible schema generation, approval/retry/concurrency all in the right place. `cache_ref=True` is the one wart (see §2.3). |
| `PromptBlock` (static + dynamic) | **Right** | Two sub-shapes are justified (markdown fixture vs async builder). Ordering via numeric folder prefix is a clever convention; registry works. Not clearly documented which wins when both paths exist for the same block name. |
| `Skill` | **Right, but inconsistent registration** | Every other primitive has a decorator; skills are Markdown-only and DB-synced, with no `@skill`. That's fine in isolation but inconsistent with the rest of the extension story. |
| `Artifact` | **Right concept, two registration paths** | `@artifact(type=…)` in `artifacts/<type>/ARTIFACT.py` plus the implicit path via `@tool(cache_ref=True, summarizer=…)` register into the same registries. Two doors to one room — simplify to one (see §4.6). |
| `EntityResolver` | **Keep, under-used** | Tiny primitive, called from `resolve_entities`. Underdocumented, but pulls weight. |

No primitive is missing. No primitive should be deleted outright. The
work is in **making `SubAgent` first-class** and **collapsing the two
artifact registration doors**.

### 2.2 Boundaries — where are they drawn wrong?

Three places have grown past their original shape and now carry too much:

1. **`framework/llm/litellm_service.py` (2,493 LOC)** is doing nine separable
   jobs: model routing, provider dispatch, message normalisation, Responses-API
   translation, Anthropic prompt caching (three independent breakpoints),
   streaming orchestration, metrics/observability, budget enforcement, and
   retry/error classification. The provider-specific code reads by
   sniffing the model name string in multiple places (`"gpt-5"`, `"claude"`,
   `"grok"`). This is the cleanest "break it into a folder" candidate.

2. **`framework/agents/agent.py` (2,051 LOC)** has a ~1,000-line `_do()` that
   interleaves planning, per-turn LLM call, tool orchestration, reflection,
   memory checkpointing, and persistence. `_prompt_mixin.py` has already
   carved off one piece; continuing that pattern (turn runner, memory,
   response-chain, persistence) is the obvious shape.

3. **`framework/database/postgresql.py` (2,758 LOC)** is a single repository
   with ~50 public methods spanning conversations, conversation parts,
   execution metrics, attachments, agents, settings, prompt configs, KB
   links, access control, and artifacts. Tenancy is safe (bound to the
   async engine), so this is pure cohesion work — split into entity-scoped
   repositories.

Everything else in the `>1,000 LOC` pile
(`knowledge_base.py`, `pgvector_db.py`, `executable.py`,
`artifact_middleware.py`, `tool_executor.py`, `records_tools.py`,
`app/endpoints/{execution,emails,artifacts}.py`) is either justified by the
subject domain or a symptom of one of the three above.

### 2.3 Coupling — where does it hide?

- **Sub-agent invocation** is split across two files with a string-match
  contract (`ToolExecutor` checks `tool_name in self.sub_agents`; the
  fake-tool contract is documented in `Agent.register_sub_agent`). A
  refactor that moves the string check without moving the invariant will
  silently break sub-agents with no test to catch it.
- **Provider-specific code paths** in `litellm_service` sniff model name
  strings in 4+ places. Adding a provider means hunting each of those.
- **Fire-and-forget persistence** couples durability to process liveness.
  Graceful shutdown drains the queue (`drain_background_tasks`), but
  SIGKILL, OOM, or ALB timeout during stream finish loses the writes.
- **Prompt assembly** has at least four entry points (decorator
  `system_prompt`, `PromptBuilder`, `block_overrides`, runtime
  `build_prompt`) and the precedence is implicit in if/else chains rather
  than documented.

### 2.4 What I explicitly checked and de-escalated

Sub-agent reports flagged several things as critical that turned out to be
safe. I'm listing them so we don't re-investigate them in Phase 2:

- **"Duplicate migration `0018_*`"** → Not a real issue. `0019_merge_0018_heads.py`
  is a proper Alembic branch-merge migration.
- **"`_run_stale_calls_cleanup` missing tenant context"** → Not an issue.
  `cleanup_stale_calls` only touches the in-memory `ACTIVE_CALLS` dict; no
  DB query, no tenant context needed.
- **"`SharedCache` is not tenant-aware"** → Not a leak today. Both
  consumers (`settings_service`, `history_rebuilder`) prefix keys with
  `{tenant}:…`. Worth turning into an enforced contract
  (tenant prefix baked into `SharedCache` itself) so new consumers can't
  regress this quietly — but not a live bug.

---

## 3. Strategic issues, ranked

Numbers in `()` are rough effort (S = <1d, M = 1–3d, L = 3–10d, XL = >10d).

### Tier 1 — fix before external deploy

1. **Streaming-write durability (M).** Tool completion rows, pre-tool text,
   and pre-tool reasoning are `fire_and_forget`
   (`framework/agents/tool_executor.py:1152`,
   `framework/agents/agent.py:1419` + `:1434`). A lost write leaves the
   conversation in an inconsistent state: the LLM history says "tool ran
   and returned X" while the DB row says "tool still running". Fix:
   `await` the terminal completion part; batch text segments and await the
   last one per turn; add an outbox-style retry for fire-and-forget writes
   that *should* survive, backed by a background reconciler.

2. **No tenant-isolation tests (M).** Multi-tenancy is cryptographically
   enforced at the auth boundary and physically enforced at the database
   boundary. We believe this is correct. We have **zero** tests that try to
   break it. Since day-1 deployment is multi-tenant, a small suite that
   authenticates as tenant A and attempts to read/write tenant B's
   conversations, KBs, artifacts, attachments, and settings is
   non-negotiable.

3. **Ingestion doesn't dedupe on reprocess (S–M).** The unique constraint
   `(kb_id, document_id, chunk_index)` blocks *exact* re-inserts, but a
   re-ingest with a different chunking strategy leaves stale chunks
   alongside new ones. Fix: delete-by-source-file-hash before bulk insert
   inside a transaction.

4. **Weak test suite, broadly (L).** The test explore agent's honest
   assessment: ~75% of "integration" tests mock the database, the LLM, or
   both. Passing CI currently proves the mocks are consistent with
   themselves. Not a rewrite-from-scratch — a targeted prune (delete the
   confidence-theatre tests) + targeted add (tenant isolation, streaming
   failure, real tool invocation, concurrency) will get us to a suite that
   catches real regressions.

### Tier 2 — fix before or shortly after external deploy

5. **Embedding-dimension tracking (S).** `DEFAULT_EMBEDDING_DIMENSION = 1536`
   is baked in, and swapping a KB to a different embedding model silently
   corrupts search (pgvector dimension mismatch at query time). Add an
   `embedding_dim` column on `kb_documents`, validate on search, refuse
   on mismatch.

6. **SubAgent as first-class tool (M).** Replace the fake-tool wrapper +
   string-match dispatch with a `Tool` subclass or a `callable_type=AGENT`
   marker that `ToolExecutor` dispatches on. The current design is a
   fragile-but-working convention; hardening it removes a whole class of
   silent-regression risk.

7. **Artifact middleware partial-artifact handling (M).** Mid-stream
   failure with an unclosed `<draft_email>…` tag currently falls back to
   raw-XML emission; the artifact is never persisted. Fix: on stream
   failure or timeout, emit a synthetic close tag and persist the partial
   artifact with `status="incomplete"` so it's visible and recoverable.

8. **Tenant in logger context (S).** `EnhancedLogger` has ContextVars for
   request_id, agent, tool, conversation_id, message_id, call_id, but no
   `tenant`. Tracing middleware tags spans with tenant; logs don't
   auto-carry it. Add `tenant_var` and populate it from auth middleware.
   Multi-tenant on day 1 makes this a real ops pain if skipped.

9. **Explicit bootstrap on tenant provisioning (S).** Today bootstrap is
   lazy-on-first-request. A crash between "create DB" and "first request"
   leaves a tenant half-provisioned. Multi-tenant day-1 means real
   provisioning flows — call `bootstrap_tenant()` at the end of
   `TenantProvisioner.provision_tenant`.

10. **Budget enforcement check-then-act race (M).** Concurrent requests on
    the same tenant can overspend by up to `concurrent_requests × max_cost`
    because the check-before-call isn't atomic. Multi-tenant billing makes
    this customer-visible. Move to Redis Lua or a distributed mutex.

11. **Router cohesion + URL prefix drift (M).** Three URL conventions in
    play (`/api/llm`, `/agent`, `/artifacts`). `timeline_builder.py` is
    813 LOC of utility code with zero endpoints, mis-filed under
    `app/endpoints/`. `execution.py` and `emails.py` are both > 1,500 LOC
    and each does ~5 things. Not a prod-blocker; worth a sweep when we're
    in the area.

### Tier 3 — tech debt to acknowledge

12. **Cooperative cancellation only.** Tools in external API calls don't
    notice cancel-token flips until they return. Switch to
    `asyncio.TaskGroup` + explicit `.cancel()` on in-flight tool tasks.

13. **Artifact vs. `@tool(cache_ref=True)` duplication.** One concept,
    two doors. Collapse into `@artifact(auto_from_tool="tool_name")` so
    there's a single declarative path.

14. **Customer extension asymmetry.** `ADDITIONAL_CONTENT_PATHS` is wired
    for prompt blocks only. Extend to skills and artifacts (both have
    `load_*_defaults()` functions that don't accept a root param today).

15. **Thread-safety gaps in content registries.** `_SUMMARIZERS` and
    `_DEFAULTS` are written during Phase-1 module imports with no lock.
    Import order is well-defined today, so this is latent; worth a
    defensive `threading.RLock` to stop it regressing.

16. **PromptBlock cache races.** `_cache` eviction and read paths share no
    lock. Low probability (CPython GIL makes individual ops atomic) but
    worth closing.

17. **Context-window pre-check.** We only count tokens after the
    response; over-long requests fail at the provider with a generic
    error. Add a pre-request estimate + typed `ContextWindowExceededError`.

18. **Reflection preamble-dropping silent UX.** When reflection rejects a
    preamble, the buffered text is discarded without a user-visible
    signal. Consider emitting a "refining…" marker so the client UI can
    explain the pause.

### Explicitly deferred

- **`litellm_service` god class decomposition.** 2,493 LOC with ~9
  responsibilities. Clear refactor target, ~week of focused work. Not a
  prod-readiness blocker. Revisit post-launch.

---

## 4. Refactor candidates, ranked by impact ÷ effort

| # | Work | Impact | Effort | Notes |
|---|---|---|---|---|
| 4.1 | Persist tool-completion parts synchronously; add outbox for text/reasoning segments | High | M | Addresses Tier-1 durability. Prereq for all streaming fault-injection tests. |
| 4.2 | Tenant-isolation test suite (5–10 tests) | High | M | Actual prod-readiness gate for multi-tenant day 1. |
| 4.3 | Chunk dedup on re-ingest (delete-by-source then insert, in a txn) | High | S | Isolated fix, tiny blast radius. |
| 4.4 | `embedding_dim` column + validation | High | S | Silent corruption → loud typed error. |
| 4.5 | Make SubAgent a first-class tool shape | Medium | M | Removes a quiet-regression landmine. |
| 4.6 | Artifact-middleware partial artifact handling | Medium | M | Only matters when streams fail mid-artifact, but that's exactly when it's most visible. |
| 4.7 | Split `framework/database/postgresql.py` into per-entity repositories | Medium | L | Pure cohesion; defer unless we're in the area. |
| 4.8 | Collapse `@artifact` and `@tool(cache_ref=True)` to one shape | Medium | S | Simplification + docs. Don't bundle with unrelated work (c.f. memory: no opportunistic migrations). |
| 4.9 | Add `tenant_var` to EnhancedLogger | Low | S | Big observability win for ops, small code change. |
| 4.10 | Explicit `bootstrap_tenant()` call during provisioning | Low | S | Closes the half-provisioned-tenant window. |

---

## 5. Phase 2 plan — deep-dive axes

Each bullet is a single sub-agent assignment producing one
`review/<axis>.md`. All nine run in parallel.

1. **Streaming & failure resilience** (`review/streaming.md`) — detailed
   audit of every fire-and-forget call, every exception path in the SSE
   lifecycle, every place a DB write can vanish. Deliverable: a table of
   (call site → failure mode → fix).
2. **Tenant scoping** (`review/tenancy.md`) — exhaustive audit of every
   query, cache key, file/S3 path, log/metric attribute, background
   worker, and ContextVar. Output: a matrix of "where tenancy is enforced"
   vs "where we just hope". Highest-stakes axis given multi-tenant day 1.
3. **Code quality & duplication & over-engineering** (`review/quality.md`)
   — one deletion-biased pass across the top ~20 largest files flagging
   defensive null checks, try/except swallowers, single-use helpers,
   redundant abstractions, `or`/nullish defaults for required data.
4. **KB correctness & durability** (`review/kb.md`) — ingestion
   transaction boundaries, embedding-dim tracking, chunk dedup on
   reprocess, retry semantics on embed failure, tenant boundary on the
   ingestion path.
5. **Test suite rebuild plan** (`review/tests.md`) — per-file
   keep/rewrite/delete list, plus the new tests to write and where they
   live (tenant isolation, streaming failure, real tool invocation,
   concurrency). No new tests written yet — agree on the shape first.
6. **API surface triage** (`review/api.md`) — router inventory with
   cohesion flags, URL prefix standardisation proposal, `/internal/*`
   policy, dead-endpoint audit (grep + call-site check), OpenAPI cleanup.
7. **Developer ergonomics** (`review/onboarding.md`) — the "first-day
   new-engineer" experience: README, `AGENTS.md`/CLAUDE.md, architecture
   doc, entry-point legibility, extension-writing story. Will draft what's
   missing.
8. **Correctness sweep** (`review/correctness.md`) — targeted read for
   unawaited coroutines, missing `await`s, context-leaking tasks, broken
   error propagation, silent `except: pass`.
9. **Caching & latency** (`review/caching.md`) — single pass to map every
   cache, its TTL, its key schema (tenant-scoped?), the hot path it
   serves, and any obvious unbounded-latency paths.

**Dropped from the plan:** LLM service decomposition (explicitly
deferred) and RAG correctness golden-set (not needed for this
engagement). Standalone "correctness & bugs" axis folded into #8 — Phase
1 surfaced specific suspects, not a general infestation.

---

## 6. Decisions taken (2026-04-22)

1. **Deployment scope:** multi-tenant on day 1. Tenant-scoping audit is
   the highest-priority Phase 2 axis; tenant-related Tier-2 items (budget
   race, bootstrap-on-provision, tenant in logger context) stay on the
   critical list.
2. **LLM service decomposition:** deferred — not a prod-readiness blocker.
   Revisit post-launch. Phase 2 does not cover it.
3. **RAG golden-set dataset:** out of scope. Not needed for this
   engagement. All references stripped from this document.
4. **Customer ships their own skills and artifact types.** `ADDITIONAL_CONTENT_PATHS`
   wiring for skills/artifacts is promoted from Wave 4 to Wave 1 — it's a
   day-1 unblock, not a nice-to-have.
5. **Customer integrates against the REST API and the Python SDK directly.**
   URL standardisation (`/api/v1/*` alias phase) promoted from Wave 4 to
   Wave 1 — cheaper to version before integration than after. SDK
   (`agentflow/`) is now in customer scope; its URL callers and any
   integration-test blockers come along for the ride.
6. **Reflection-preamble UX signal:** promoted from Wave 4 to Wave 2 —
   cheap polish, visible to customer.
7. **`@artifact` + `@tool(cache_ref=True)` consolidation:** stays in the
   plan but as Wave 3 — pure cleanup, no customer surface.

---

## 7. Phase 2 findings — cross-axis synthesis

Nine parallel deep-dives completed; full reports in `review/<axis>.md`. Key
cross-axis patterns:

### 7.1 New Tier-1 items surfaced in Phase 2

These were not in §3 after Phase 1 but are prod-readiness blockers:

- **Webhook signature verification.** `app/endpoints/journey_webhook.py`
  and `app/endpoints/vapi_webhook.py` have no visible auth. If signature
  validation isn't happening inside the handler body, either receiver is a
  trivial forgery surface. **Audit before external deploy.** (`review/api.md` §7)
- **Context-var leakage in batch worker.** `app/lifespan.py:228–239` — the
  `set_current_tenant(name)` / `finally: set_current_tenant(None)` pattern
  inside the `async with sem:` block has a subtle redefinition-per-iteration
  issue in all three worker loops (batch, scheduled-jobs, cache-cleanup).
  Under exception paths, context can leak to the next iteration. (`review/correctness.md` §1)
- **Prompt-block cache fairness under multi-tenant load.** Global `_cache`
  dict with fixed 1200-entry eviction threshold doesn't allocate fairly
  across tenants; a noisy tenant can evict another's blocks. Not a leak, a
  performance/fairness regression. (`review/tenancy.md` finding H1)

### 7.2 Reinforced Tier-1 items from Phase 1

Phase 2 confirmed and sharpened:
- **Streaming durability** (fire-and-forget outbox) — outbox proposal
  sketched in `review/streaming.md` §6; same-shape migration.
- **Tenant-isolation test suite** — shape detailed in `review/tests.md` §2;
  tenant A authenticates against tenant B, matrix across every resource type.
- **Chunk dedup on re-ingest** — concrete migration shape in `review/kb.md`.
- **Embedding-dim tracking** — add a column on `kb_documents`, validate on
  search; details in `review/kb.md`.

### 7.3 Surprises worth flagging

- **Sub-agent cancellation is not threaded through the root's call_id.**
  Cancelling the root stops the root's polling only; nested sub-agent tasks
  continue running, burning tenant budget. (`review/streaming.md` §3)
- **Concrete agents are empty shells, all differentiation in DB.** Intended,
  but means a typo in decorator config has no static-analysis backstop.
  Phase 1 already flagged; Phase 2 didn't find reason to elevate.
- **Multi-vector fields accept arbitrary strings** but only the hardwired
  four are wired through search. Custom fields silently waste embedding API
  calls. (`review/kb.md`)
- **Artifact middleware's "fallback to raw" path discards the partial
  buffer** before streaming the raw content. The partial is recoverable and
  we're throwing it away. (`review/streaming.md` §8)
- **Code-quality pass finds ~27 concrete deletions totalling 240–320 LOC.**
  Three single-PR cleanup opportunities: validation helper consolidation,
  exception-swallower pattern, dead-code removal. (`review/quality.md`)
- **Caching correctness is actually in great shape** post-PR #313. The gap
  is observability: no hit/miss metrics on KB registry or Anthropic prompt
  cache. (`review/caching.md`)
- **The single highest-leverage doc change is a missing `docs/architecture.md`.**
  Engineers can run the repo in 15 minutes and write extensions, but
  cannot trace a request end-to-end without reading 4+ source files. 90
  minutes of writing buys 10× onboarding speed. (`review/onboarding.md`)

### 7.4 Items Phase 2 downgraded

- **Budget-enforcement race** (§3 item 10): still a concern, but the quality
  and caching audits found no evidence of current customer-visible impact.
  Downgrade to Tier 3 for *this engagement*; revisit when concurrency scales.

---

## 8. Phase 4 execution plan — proposed waves

Four waves, landing incrementally per user preference. Each item has an
owner line that will reference an eventual PR when it lands. Waves 2–4 are
*proposed*; Wave 1 items I'm asking for sign-off on now.

### Wave 1 — before external deploy (prod-readiness gate)

Ten items; low-structural-risk; each a single PR or bundled with
neighbours where the scope is tight.

| # | Item | Effort | Files touched (rough) | Depends on |
|---|---|---|---|---|
| W1.1 | Webhook signature verification audit + fix | S | 2 routers | — |
| W1.2 | Context-var leakage fix in 3 worker loops | S | `app/lifespan.py` | — |
| W1.3 | Chunk dedup on re-ingest (delete-by-source in txn) | S | `framework/knowledge/vectordb/pgvector_db.py`, migration | — |
| W1.4 | `embedding_dim` column + validation | S | `kb_documents` migration, search path | — |
| W1.5 | Tenant-isolation test suite (first cut: conversations + KBs + artifacts) | M | `tests/security/`, fixtures | testcontainers fixture |
| W1.6 | Outbox for `complete_execution_part` + pre-tool text/reasoning | M | `framework/services/`, 3 call sites, migration, new worker | — |
| W1.7 | Emit terminal `Event.error` on every unhandled SSE exception | S | SSE generator wrapper | — |
| W1.8 | `tenant_var` in `EnhancedLogger` + populate from auth middleware | S | `framework/logging/`, `framework/middleware/` | — |
| W1.9 | Customer extension symmetry — wire `ADDITIONAL_CONTENT_PATHS` through skills + artifacts | S | `core/tenant_bootstrap.py`, tests | — |
| W1.10 | `/api/v1/*` URL standardisation — **alias phase only** (new prefix mounts beside old paths; no deprecation yet) | M | all 32 routers, SDK, tests | — |

**Estimated wave duration:** ~8–12 working days if attacked in parallel;
14–20 sequentially.

**Proposed PR grouping:**

- **PR A — "small hygiene bundle"** (W1.1 + W1.2 + W1.7 + W1.8). Four small, isolated fixes. One commit per item for easy bisect. ~1 day.
- **PR B — "KB hardening"** (W1.3 + W1.4). Single Alembic migration, touches the same files. ~1 day.
- **PR C — "customer extension symmetry"** (W1.9). Tiny; could bundle with PR B but keep it separate for clarity given the customer-facing behaviour change. ~½ day.
- **PR D — "outbox for streaming writes"** (W1.6). Load-bearing; its own PR. ~2–3 days.
- **PR E — "tenant isolation test suite"** (W1.5). Needs fixture infra first. Land after PR A so the bundled fixes don't collide. ~2–3 days.
- **PR F — "REST API v1 alias phase"** (W1.10). Adds `/api/v1/*` mounts as aliases; old paths keep working. SDK updated to hit v1 in same PR. No deprecation/sunset yet — that's Wave 2. ~2–3 days.

### Wave 2 — first month after deploy

- W2.1 SubAgent as first-class tool (remove fake-tool wrapper + string-match dispatch).
- W2.2 Artifact-middleware partial-artifact persistence on stream failure.
- W2.3 Sub-agent cancellation threading (via `ExecutionContext.cancellation_token` propagation).
- W2.4 Explicit `bootstrap_tenant()` during `TenantProvisioner.provision_tenant`.
- W2.5 Expand tenant-isolation test suite to remaining resource types.
- W2.6 Real-tool-invocation test suite (one family at a time).
- W2.7 Cache observability — hit/miss metrics on KB registry, Anthropic prompt cache.
- W2.8 Reflection-preamble UX signal (emit "refining…" event when reflection rejects preamble).
- W2.9 URL migration finalised — legacy paths deleted outright (no back-compat window; AgentFlow is pre-production). `/api/v1/*` is the one true customer-facing URL shape.

### Wave 3 — quality & legibility sweep (when velocity allows)

- W3.1 The ~27 quality-pass deletions, grouped into 3 PRs: validation-helper consolidation, exception-swallower fix, dead-code removal.
- W3.2 Missing `docs/architecture.md` — request lifecycle + module boundaries + tenancy + prompt assembly + tool approval.
- W3.3 README restructure (quick-start, local-dev database optionality, fix broken references).
- W3.4 Router splits — `execution.py` → agent_execution + conversation moves; relocate `timeline_builder.py` out of `endpoints/`.
- W3.5 Dead-endpoint removal (starting with the deprecated `PATCH /attachments/{id}`).
- W3.6 Concurrency test suite.
- W3.7 `@artifact` + `@tool(cache_ref=True)` consolidation — single decorator path.

### Wave 4 — explicit deferrals (acknowledged tech debt)

- `litellm_service.py` decomposition (user-deferred).
- `framework/database/postgresql.py` repository split.
- ~~URL migration phase 3 — delete old paths after sunset window.~~ (Completed in W2.9; no sunset window was needed.)

---

## 9. Execution status

Wave 1 plan agreed (2026-04-22). Six PRs scoped (A–F above), ordered so
small-hygiene lands first and URL-alias phase lands last (largest surface
change). Each PR branches off `dev`; this review branch holds the
assessment artifacts only.

Python SDK (`agentflow/`) is included in PR F's scope for URL updates.
Any SDK integration tests still blocked on M2M auth are tracked
separately; the URL migration doesn't unblock them.

---

## 10. Tracking artifacts

- `REVIEW.md` (this file) — architectural assessment + plan.
- `review/` — per-axis deep-dive reports (9 files, Phase 2).
- `review/flows/` — end-to-end flow walkthroughs (Phase 3 — not yet populated).
- `CHANGELOG-REVIEW.md` — running log of code changes merged out of this work.

No code changes yet. No commits yet beyond this document and the nine review files.
