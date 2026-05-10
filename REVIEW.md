# AgentFlow Code Review Rules

This is the review contract for `SynclyUS/agentflow`. Use it with `AGENTS.md`,
`.cursor/rules/*`, and the diff in front of you. The point of review here is to
catch production failures in a multi-tenant streaming agent backend, not to restate
generic Python style.

## Review Bar

Block or request changes when a diff can cause any of these outcomes:

- Cross-tenant or cross-user data access, including background jobs, batch jobs,
  artifacts, files, conversations, knowledge bases, or cancellation endpoints.
- A route contract drift that breaks current clients, generated docs, SDKs, or
  internal machine-to-machine callers.
- A streaming path that can leak SSE slots, lose cancellation, double-persist,
  emit events that cannot be replayed, or show content that is not durably recorded.
- A migration or deploy change that can start new code against an old schema, create
  multiple Alembic heads, drop tenant data, or rely on health/docs-only mode for real
  tenant work.
- A prompt, model, tool, provider, or sub-agent change that silently changes runtime
  behavior without a targeted test or eval signal.
- A runtime config change that only works locally because required ECS, GitHub
  Actions, Auth0, Redis, Aurora, Datadog, or uv pinning was not considered.

Prefer comments that name the exact failing contract and the smallest acceptable
fix. Do not spend review budget on formatting, import sorting, type-checker output,
or ordinary lint issues unless they hide a production bug.

## Required Context Pass

Before reviewing, identify the touched domain and read the matching source of truth:

| Touched area | Read before reviewing |
|---|---|
| Routes, auth, SSE, cancellation | `.cursor/rules/03-api-and-streaming.mdc`, `docs/architecture.md` |
| Agents, sub-agents, tools, prompts, artifacts, skills | `.cursor/rules/02-agents-and-tools.mdc`, `docs/extending.md` |
| Tenant DBs, migrations, deploy/runtime | `.cursor/rules/00-project-overview.mdc`, `.cursor/rules/05-testing-and-ops.mdc`, `docs/deployment.md` |
| KB/RAG/search/document ingestion | `.cursor/rules/04-knowledge-bases.mdc` |
| Logging, diagnostics, observability | `.cursor/rules/07-enhanced-logger-usage.mdc`, `framework/security/redaction.py` |
| Eval/meta-loop changes | `meta/program.md`, `.cursor/rules/05-testing-and-ops.mdc` |

If a review claim depends on an identifier, endpoint, env var, agent name, prompt
block, tool, or migration revision, verify it in the current tree with `rg` or
`ast-grep` before commenting.

## API And Route Contracts

- Customer-facing application routes belong under `/api/v1/*`. The fixed exceptions
  are root probes (`/`, `/health`, `/ready`), internal server-to-server routes
  (`/internal/*`), Vapi/call paths registered upstream, and docs when public docs are
  enabled. Do not reintroduce legacy `/agent/*`, `/api/<name>/*`, unversioned
  `/agents`, `/models`, or duplicate aliases unless the compatibility contract is
  explicit and tested.
- Endpoint modules should parse, authenticate/authorize, validate, and delegate. Do
  not move framework/business logic into FastAPI handlers when a service or framework
  module already owns the behavior.
- Pydantic request models are part of the public API. When a field is removed,
  renamed, made strict, or given a new default, review both current clients and tests.
  Do not let `None`, empty lists, or omitted fields accidentally mean "keep old value"
  when the API contract says they clear or override state.
- Keep structured error behavior intact. Production-like environments should return
  stable `code`, `message`, `request_id`, and optional details where enabled, with
  CORS headers preserved even on early middleware failures.
- User routes must require user principals. Machine-token access must be explicitly
  guarded with the right M2M scope and route-level principal guard. Do not widen a
  user-facing endpoint to machine tokens by sharing a looser dependency.
- For ownership failures, use the repo's hidden-404/fail-closed pattern when exposing
  existence would leak private tenant/user resources.

## Streaming, SSE, And Durable State

- All new streaming responses should use `framework/utils/sse.py:create_sse_response`
  or preserve its full contract: `text/event-stream`, `X-Accel-Buffering: no`, slot
  capacity, heartbeat/shutdown behavior, timeout, disconnect cancellation, and exactly
  once slot release.
- Acquire SSE capacity before creating provider streams or other expensive resources,
  and release capacity on setup failure, `CancelledError`, `GeneratorExit`, timeout,
  and normal completion. Cursor Bugbot repeatedly found slot and lease leaks here.
- `POST /api/v1/agent/{agent_id}/chat` is the canonical customer streaming path.
  Preserve `call_id`, `parent_call_id`, `root_call_id`, event ordering, sequence
  allocation, request lock release, and cooperative cancellation.
- Visible assistant deltas must match durable persistence. If the client can observe
  content, there must be an outbox or checkpoint path that eventually makes the
  tenant DB reflect it. Avoid direct DB writes that bypass the outbox contract on the
  hot path.
- Outbox handlers must be idempotent. New handlers need stable primary keys or
  conflict behavior so retry and crash recovery cannot duplicate user-visible text,
  reasoning, tool parts, or artifact events.
- Do not let metrics, logging, span annotation, title generation, memory creation, or
  cleanup code throw from `finally` paths in a way that masks the original exception,
  leaks request locks, or prevents SSE/LLMObs shutdown.
- GZip, buffering, and middleware changes must be checked against streamed responses.
  Review for empty chunks, missing flushes, and browser-readable CORS errors.

## Auth, Tenancy, And Data Boundaries

- AgentFlow uses database-per-tenant PostgreSQL. Do not add tenant columns as an
  isolation substitute inside tenant DBs. The active tenant is a `ContextVar` managed
  by `framework/database/connection.py`.
- A request's tenant must come from verified Auth0 user claims or a verified machine
  token plus matching tenant header. Never trust client-supplied tenant/user fields
  as authorization.
- Any code calling `get_database()` must have an active tenant context unless it is
  deliberately using an unscoped health-check/admin path. Missing tenant should fail
  closed for tenant data operations.
- Background tasks, outbox workers, scheduled workers, batch processors, and sub-agent
  fan-out must enter `tenant_context(name)` or inherit a known safe context snapshot.
  Review concurrent `asyncio.create_task` and fire-and-forget calls for tenant leakage.
- Ownership checks must cover status, output, poll, cancel, message, file, artifact,
  approval, and background-job endpoints, not only creation. Polling endpoints are
  common leak points.
- BYOK, tenant LLM config, and tenant external API keys must resolve provider ownership
  with `get_model_provider(model)` where relevant. Existing encrypted tenant rows that
  fail to decrypt or produce empty values must fail closed, not fall back to platform
  credentials.
- `DEV_AUTH_BYPASS=true` is local only and guarded by settings. Do not make tests or
  deployment paths depend on it for production-like behavior.

## Migrations, Persistence, And SQL

- Alembic must have a single head before and after migration changes. Review branch
  points, merge revisions, upgrade/downgrade behavior, and whether a no-op downgrade
  is intentional and documented.
- Production deploy order is build image, register migration task with the new image
  and env, run tenant-aware migrations, deploy ECS services, then smoke-test `/health`,
  `/ready`, and a versioned route.
- Tenant migrations run through `scripts/migrate_tenants.py`. It must create or select
  the tenant database first, then run Alembic. Do not run real tenant migrations in
  `AGENTFLOW_ALLOW_NO_DATABASE` health/docs-only mode.
- For hot tenant tables, preserve deploy-safe index patterns such as
  `CREATE INDEX CONCURRENTLY` / `DROP INDEX CONCURRENTLY` inside Alembic autocommit
  blocks.
- With asyncpg, avoid optional SQL predicates like `:tenant_id IS NULL OR field =
  :tenant_id` when a single parameter appears in incompatible inference positions.
  Prefer dynamic WHERE clauses and explicit casts.
- Persistence changes must consider retries, crash recovery, duplicate delivery,
  stale leases, and concurrent workers. Batch jobs, outbox rows, scheduled jobs, and
  conversation runs all need idempotency and owner scoping.
- Do not mutate detached ORM rows or cached service state and assume it is persisted.
  Review cache invalidation and tenant-scoped service calls when settings, prompts,
  skills, artifacts, or KB assignments change.

## Agents, Sub-Agents, Tools, And Background Work

- `@agent` and `@sub_agent` configure classes; `agents/__init__.py` registration makes
  them available. New or renamed agents must keep decorator names, DB names, and
  factory registration aligned.
- Sub-agents must inherit `SubAgent` and declare `parents=[...]` as a list. Tools do
  not cascade through the parent graph; each agent only sees tools explicitly targeted
  through `@tool(agent=...)` or tenant DB assignment.
- Tool decorators are runtime contracts. Review `agent=`, `require_approval`,
  `retry_config`, `inject_context_on_error`, visibility flags, progress streaming, and
  result-cache/artifact summarizer registration together.
- `tools/internal/load_skill.py` is globally registered but runtime-scoped to the
  calling agent's assigned skill catalog. Do not reintroduce guessed-name skill probing
  or cross-agent skill reads.
- Non-blocking tools and background sub-agents must persist `batch_jobs`/items, refresh
  leases, expose stable public statuses, enforce owner/agent/conversation access, and
  support cancellation or stale-lease recovery.
- Approval-required tools must emit approval events even when verbose output is
  suppressed, and approval responses must be scoped to the caller's tenant/user.
- For long-running or async-generator tools, review partial progress events, final
  result semantics, cancellation cleanup, and direct-call behavior.

## Prompts, Models, Artifacts, And Provider Behavior

- Prompt and content folder names are canonical. Numeric prompt prefixes only control
  render order; underscore-prefixed template/example folders must stay undiscovered.
- Prompt block placement (`system` vs `user`), scope (`conversation` vs `turn`), cache
  mode, TTL, and agent targeting are behavior, not copy. Review cache-key stability,
  per-request context, and provider prompt-cache effects.
- If prompt/model/tool changes affect behavior, require a targeted eval or regression
  test. Net-new eval runs must be uploaded to the hosted eval dashboard through
  `scripts/eval/experiment.py`, `scripts/meta_loop.py`, or `scripts/eval/upload.py`.
- Use `framework/llm/model_registry.py` as the source of truth for supported models,
  provider aliases, reasoning-effort mapping, context windows, costs, and temperature
  normalization. Do not infer provider ownership from the LiteLLM raw prefix when
  tenant credentials or policy are involved.
- Provider batch changes must validate provider support, submitted/terminal states,
  result extraction, cancellation, webhook safety, and per-item failure handling.
  Missing provider fields should not default to success.
- Artifacts are dual contracts: backend schema and frontend/runtime event shape. Review
  `ARTIFACT.py`, content/state schemas, `EventAction` summary schemas, backend action
  routes, manifest output, follow-up triggers, and parser/cache invalidation together.
- HTML and motion canvas artifacts must keep sandbox validation, byte caps, banned
  tags/attributes, allowed asset links, and duration limits intact.
- Do not tell the model to emit a wire format that conversation history, parsers, or
  artifact resolvers do not actually produce. Recent review misses included prompts
  referencing artifact tags absent from history.

## Knowledge Bases And Retrieval

- PGVector is the production vector store. Do not add FAISS/Chroma paths or fallback
  behavior unless the architecture changes explicitly.
- KB reads are visible only to tenant admins, public KBs, or the creating user.
  Unauthorized reads should return hidden 404s where existence would leak.
- Agent runtime retrieval must pass both checks: the requested KB is assigned to the
  agent and the caller satisfies the same owner/public/admin policy as direct KB reads.
- KB search request models are strict. Removed fields such as per-request reranker
  model overrides should fail validation. `filters_sql` must stay rejected in favor of
  structured `metadata_filters`.
- `alpha`, `vector_weight`, and `keyword_weight` must remain mutually consistent.
  Validate aliases in one shared normalization path so REST, agent-scoped search, and
  chat-time retrieval cannot drift.
- Website KBs marked `needs_refresh` should return `409` before search/retrieval, not
  serve stale results. Refresh and ingest paths need rollback behavior when crawling,
  S3, unsafe URL checks, or vector writes fail.
- Review source-path and basename deletion carefully. Ambiguous document identifiers
  must not delete broad sets of vector rows or orphan persisted source config.

## Deployment, Runtime Config, And Observability

- `.github/workflows/deploy.y*ml` and `.github/scripts/**/*` are protected surfaces.
  Deployment behavior usually belongs in the shared workflow or documented inputs, not
  ad hoc repo-local scripts.
- CI and Docker pin `uv==0.11.7`; do not regenerate `uv.lock` with a drifting uv
  version. Python runtime is 3.11 in CI/Docker, with package metadata allowing
  `>=3.11,<3.13`.
- Production startup requires `DATABASE_URL` or complete `AURORA_*`. `/health` proves
  liveness only; `/ready` is DB-backed and should not require tenant context.
- Worker mode, `TENANT_NAMES`, `PREWARM_TENANTS`, Redis, and scheduled/batch/outbox
  loops affect real runtime behavior. Review defaults for both API and worker replicas.
- Datadog and ddtrace config is read at process startup. Do not set `DD_API_KEY`,
  `DD_TRACE_ENABLED`, `DD_LLMOBS_ENABLED`, or `DD_LLMOBS_ML_APP` too late in lifespan
  code and expect instrumentation to pick it up.
- `get_logger()` returns `EnhancedLogger`, not stdlib `logging.Logger`. Format message
  strings before calling logger methods, and use `event=` / `data=` fields
  intentionally.
- Externally visible tool errors, diagnostics, and logs that may contain credentials,
  tokens, headers, provider payloads, or tool inputs should use
  `framework/security/redaction.py`.
- LLMObs spans and metrics must be best-effort and non-fatal. They must not break LLM
  calls, background jobs, cache reads, or cleanup on annotation failures.

## Tests And Verification Expectations

- Match tests to risk. For route/auth/tenant changes, prefer focused API or security
  tests. For streaming changes, cover disconnect, setup failure, cancellation, and
  partial persistence. For migrations, run `uv run alembic heads` and test upgrade
  paths when possible.
- Use real-ish data factories and state assertions. Avoid ping tests, hardcoded fake
  IDs, trivial shape checks, or tests that skip whenever dependencies are missing.
- Common targeted suites:
  - `uv run pytest tests/unit tests/contract -m "not slow and not real_api and not live" --no-cov`
  - `uv run pytest tests/component -m "not slow and not real_api and not live" --no-cov`
  - `uv run pytest tests/security -m "not real_api and not live" --no-cov`
  - `uv run python -m scripts.eval.tool_map` for tool-agent assignment changes
  - `uv run alembic heads` for migration changes
- For docs-only changes, at minimum run `git diff --check` and a Markdown sanity check.
  If the doc names current commands, routes, env vars, or files, verify those names in
  the tree.
- Do not accept "covered by CI" when the diff touches behavior that CI's docs-only
  filters might skip, draft PRs that skip automated Synclinator, or code paths gated by
  external providers.

## Cursor Bugbot Signals To Internalize

Last-30-day Cursor review comments are a strong signal for recurring blind spots:

- High-risk hot files: `app/endpoints/execution.py`,
  `framework/agents/agent.py`, `framework/llm/litellm_service.py`,
  `framework/database/postgresql.py`, endpoint auth helpers, KB endpoints, artifact
  parsers/state, provider batches, and deployment workflow code.
- Recurring high-severity misses: client-writable state changing backend linkage,
  ineffective or leaked SSE slot limits, migration tasks losing secrets, route guards
  bypassing authorization, missing fail-closed key handling, multiple Alembic heads,
  strict schema/runtime mismatches, provider states defaulting to success, and prompts
  describing formats the runtime never emits.
- Recurring medium-severity misses: `None`/empty value semantics, narrow exception
  handlers in best-effort paths, missing cleanup on assertion or setup failure,
  ContextVar mismatches, stale cached objects, partial rollback gaps, SQL string
  assembly defects, and tests patched against nonexistent attributes.
- Treat Bugbot comments as prompts to verify reality, not as proof. Re-check the
  current diff and surrounding code before repeating a historical finding.

## Review Output Expectations

Start with findings, ordered by severity. Each finding should include the file/line,
the failing AgentFlow contract, why the current tests would not catch it, and the
smallest fix or test that would make the change acceptable.

If no blocking issues are found, say so and name the residual risk: missing live
provider coverage, no DB-backed local run, docs-only validation, eval not run, or
similar. Keep summaries short; the value is in precise, repo-specific findings.
