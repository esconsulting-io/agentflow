# AgentFlow Architecture

This document traces a single request end-to-end and names the source
files that own each step. Decorator reference, directory structure,
and feature-specific guidance live in `AGENTS.md` (imported by
`CLAUDE.md`) and the rule files under `.cursor/rules/` — this doc
complements them rather than duplicating them.

The [architecture decisions](architecture-decisions.md) record the agreed access, model, provider, budget and connection policies.

## 1. Request lifecycle

`POST /api/v1/agents/{agent_id}/chat` is the canonical customer streaming path. Tool and
sub-agent direct invocations
(`POST /api/v1/agents/{agent_id}/tools/{tool_id}/run`,
`POST /api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run`) share the same spine
without the turn loop.

```
HTTP POST /api/v1/agents/{agent_id}/chat  (router in agentflow_core/app/endpoints/execution.py)
  |
  v
TracingMiddleware + SelectiveGZipMiddleware + CORS   (mounted in agentflow_core/app/asgi.py)
  |
  v
Security(get_current_principal)        (agentflow_core/app/middleware/auth/)
  |-- JWT verified via JWKS (user token OR client-credentials machine token)
  |-- User and machine principals resolved from verified JWT claims
  |-- Service-delegated user exchange requires the route's signed scope
  |     (unscoped routes reject delegated tokens by default)
  |-- _apply_tenant_context()
  |     -> validate_tenant_name()
  |     -> set_current_tenant()        (agentflow_core/database/connection.py)
  v
chat_with_agent()                      (agentflow_core/app/endpoints/execution.py; HTTP adapter)
  v
start_agent_chat() / execute_agent_chat() (agentflow_core/app/agent_chat_execution.py; also Slack/Teams/MCP/evals)
  |-- try_acquire_request_lock()       (dedup on (conversation_id, message_id))
  |-- _set_request_tool_context()      (bearer/tenant/user ContextVars)
  |-- get_agent_by_id()                (DatabaseBackedRegistry; lazy per tenant)
  |-- admit user input/run + reserve its sequence block durably
  |-- acquire/adopt the conversation root-turn write authority
  |-- parallel preparation: canonical history rebuild, attachments, KB search,
  |                         entity resolution, context blocks, user profile/settings
  |-- agent.run(...)                   (Executable.run in agentflow_core/models/executable.py)
  v
Executable.run()
  |-- register_call(call_id)           (agentflow_core/cancellation.py)
  |-- build ExecutionContext, emit START
  |-- delegate to self._do(...)
  v
Agent._do()                            (agentflow_core/agents/agent.py)
  |-- build system prompts (cached base + per-request addendum)
  |-- turn loop:
  |     |-- check cancellation and remaining turns, prepare history and fit tool results
  |     |-- self.chat() -> catalog policy, budget admission, provider transport
  |     |    -> DELTA events; tool_calls collected
  |     |-- recover eligible pre-output failures within the stream retry deadline
  |     |-- if tool_calls -> ToolExecutor.execute(...)
  |     |                    (agentflow_core/agents/tool_executor.py)
  |     |-- append results, checkpoint delegated turn budget and continue
  |     +-- on final content -> response checks -> public run finalization
  v
create_sse_response(gen, cancel_on_disconnect=...)   (agentflow_core/streaming/response.py)
  |-- try_acquire_sse_slot()           (agentflow_core/streaming/capacity.py; bounded semaphore, 503 when full)
  |-- encode Event -> "data: {...}\n\n"
  |-- direct stream: cancel on disconnect when requested; detached chat: close the subscriber
  |-- disconnect cleanup: shielded from the disconnect's cancellation, 5s bound per step
  |-- on shutdown: mark_sse_shutting_down() rejects new slots
```

Persistence runs alongside the event stream: user message part at
request start; assistant text / reasoning segments and tool-part
completions enqueued via `enqueue_outbox` (see §6); execution metrics
at END. Cancellation is cooperative — `POST /api/v1/cancel/{call_id}` (in
`agentflow_core/app/endpoints/cancellation.py`) calls `cancel_call(call_id)`, which
sets the `asyncio.Event` registered by `Executable.run`; polling tools
check `context.cancellation_token`.

## 2. Module boundaries

- `main.py` — uvicorn shim. Imports `agentflow_core.app.asgi:app`.
- `app/` — HTTP surface. `agentflow_core/app/asgi.py` builds the FastAPI app, mounts
  middleware (CORS, GZip, tracing), wires `agentflow_core/app/lifespan.py`, and
  mounts customer-facing routers under `/api/v1/*`. Fixed internal
  exceptions remain outside `/api/v1` (`/internal/*` and health probes).
  `agentflow_core/app/endpoints/*.py` parse inputs, check
  authZ, then delegate to framework services. `agentflow_core/app/endpoints/shared.py`
  holds cross-endpoint helpers. `agentflow_core/app/middleware/` owns ASGI/auth
  middleware. `agentflow_core/app/endpoints/principal_guards.py` applies endpoint-specific
  scopes to verified user and machine principals while preserving explicit
  tenant-admin fallback; scoped FastAPI dependencies also keep
  service-delegated user tokens confined to their signed runtime scopes.
- `framework/` — the engine. `agents/` (base `Agent`, `SubAgent`,
  `AgentFactory`, `ToolExecutor`, memory, history), `models/` (the
  `Executable` protocol, `Event`, `ExecutionContext`), `tools/`
  (registry, manager, schema validation), `prompts/` (registry,
  builder, discovery), `knowledge/` (RAG + PGVector), `llm/`
  (provider selection, native transports and LiteLLM transport), `services/` (persistence:
  conversation, execution, approval, outbox), `database/`, `workers/`
  (batch, scheduled, outbox, stale-call cleanup), `bootstrap/`
  (application startup, tenant pre-warm, and system-data convergence),
  `execution/` (request preparation and attachment assembly),
  `observability/`, `cancellation.py`, `streaming/` (SSE responses,
  capacity, event JSON, stream wakes). Framework code
  must not import from `app/`; `agentflow_core/bootstrap/` is the composition-root
  exception that imports concrete `agents/` and extension modules at startup.
- `agents/` contains the bundled implementations. At startup `agentflow_core/bundled/agents/__init__.py` discovers decorated classes and registers their configured names with `AgentFactory`. Installed extensions register their own implementations.
- `tools/` — tool implementations grouped by domain. Auto-imported
  by `agentflow_core.tools.discovery` at Phase 1 startup.
- `prompts/`, `artifacts/`, `skills/` — **content primitives**
  (folder-per-item). See §7 and `docs/guides/extensions/content-discovery.mdx`.
- `config/` — `agentflow_core/config/settings.py` centralises env reads; exports
  `settings`, `MAIN_AGENT_NAME`, retrieval defaults, content-pack path
  lists, Auth0 claim keys.
- `migrations/` — Alembic, baseline at `0001_baseline_schema.py`.

See `.cursor/rules/00-project-overview.mdc` for the full directory map.

## 3. Multi-tenancy

AgentFlow is **database-per-tenant** PostgreSQL. The tenant *is* the
database: the database name equals the tenant name (`validate_tenant_name`,
`DatabaseEndpoint.url_for`), the database-owner catalog comment is accepted
only when its `tenant` equals `datname` (`agentflow_core/database/tenant_catalog.py`),
and code that must prove which tenant it is in compares against
`current_database()` (for example `agentflow_core/budget/operator_repair.py`,
`agentflow_core/tools/sandbox/credential_policy.py`). Nothing needs a tenant column
to find a row.

### Tenant identity stored as data

Some tenant tables still store the tenant name in a column. Each such column is
either **provenance** or **routing-by-data**. Provenance records who owned a row
that is reported, reconciled or audited outside this database. Routing-by-data
repeats the database name so that queries can filter on it; it is debt
(audit item CQ-036, rulebook DATA-4).

- **Provenance (kept).** Usage ledger and rollups: `llm_usage_events`,
  `usage_summary_*`, `tenant_month_spend`, `persistence_outbox.usage_tenant_name`.
  Provider and session evidence: `provider_attempt_evidence`,
  `runtime_session_snapshots`. Funder accounting: `funder_authorities`,
  `funder_enrollment_requests`, `budget_funding_provider`,
  `historical_exposure_holds`, `historical_exposure_exclusions`. Audit:
  `admin_audit_events`, `budget_change_audit`. These rows are immutable
  evidence or are reconciled against installation-control records keyed by
  tenant, so they keep the name they were written under. Writers set the
  column from the bound tenant (`get_current_tenant()`), which is the database
  name; there is no database default.
- **Routing-by-data (debt).** `cached_results.tenant_id`,
  `scheduled_job_executions.tenant_id`, `slack_oauth_states.tenant_id` and the
  `tenant_id` key in `batch_jobs.metadata` are being dropped. Also
  routing-by-data today: `scheduled_jobs.tenant_id`,
  `client_request_cancellation_fences.tenant_id`,
  `evaluation_request_receipts.tenant_id`,
  `slack_user_link_oauth_states.tenant_id` and
  `principal_display_profiles.tenant_name`. Queries filter these on the
  current tenant name, so a row whose label differs from the database name
  cannot be seen.
- **Not tenant identity.** `tenant_mappings.agentflow_tenant` is a host-owned
  directory entry. It maps an external provider scope (a Slack team, a Teams
  tenant) to an AgentFlow tenant, and hosts read and write it through the admin
  `tenant-mappings` routes. Core never uses it to choose a tenant database or
  to select rows. `teams_bots.microsoft_tenant_id` is a Microsoft Entra tenant.

New tables do not get a tenant column. A new provenance column needs a stated
reason: the row is read, reconciled or audited outside this database.

**Restore and rename.** Restoring a tenant database under its own name needs
nothing. Restoring or cloning it under a different name makes it a different
tenant, which requires:

1. Enrolling the new database (catalog comment membership, migration heads)
   through tenant provisioning. The old comment names the old tenant and is
   rejected.
2. Running `agentflow_core/scripts/audit_tenant_labels.py --tenant <new>`. It is read-only and
   reports every `tenant`, `tenant_id` or `tenant_name` column whose values
   differ from the database name.
3. Relabelling routing-by-data rows to the new name while they still exist. If
   they are not relabelled, scheduled jobs stop being claimed, batch jobs and
   cancellation fences no longer match, and display profiles disappear.
4. Leaving provenance rows unchanged. They record who incurred the usage or made
   the change, and installation-control billing evidence refers to the old name.
   Reports for the new tenant start empty, and a new control-database billing
   scope must be registered before the tenant can dispatch.

The installation-control database is the deliberate exception. It owns the
installation-global provider catalog, billing scopes, credential versions, immutable rate
cards, dispatch attempts, and exact execution charges shared by every API and worker replica.
Tenant databases continue to own tenant provider configuration and policy. A tenant
configuration is not dispatchable until its corresponding control-database billing scope is
registered. Deleted or failed tenant configurations do not cause billing evidence to be
deleted; immutable control records are retained for audit.

`AGENTFLOW_INSTALLATION_ID` identifies the control data's owner, not a process or replica. All
replicas for one installation use the same UUID and control database. Backup and restore must
move those two facts together. An environment clone must receive a new control database and a
new installation UUID; re-keying an existing control database is unsupported because it would
change the owner encoded in existing accounting evidence.

- **ContextVar propagation.** `agentflow_core/database/connection.py`
  defines `_current_tenant: ContextVar[str | None]`.
  `set_current_tenant(name)` validates against `_VALID_TENANT_RE` and
  binds the contextvar. `get_database()` reads it, caches an async
  `PostgreSQLSessionPool` per tenant, and builds the URL via
  `_build_tenant_database_url` (Aurora creds preferred; falls back to
  rewriting `DATABASE_URL`'s path).
- **Engine and session lifecycle.** `TenantDatabaseRegistry` owns one
  `AsyncEngine`/QueuePool per active tenant per process. `AsyncSession`
  remains one per task/unit of work through the existing
  `db.async_session_factory()` async-context call shape; sessions and
  connections are never shared. The managed lease/admission/eviction path is
  opt-in with `DB_TENANT_REGISTRY_ENABLED` so its first rollout is reversible.
  When idle eviction is enabled, TTL sweeping and capacity LRU replacement
  only remove entries with zero active leases and zero checked-out pool
  connections. Registry removal is serialized; engine disposal runs after the
  lock is released.
- **Where it gets set.** `agentflow_core/app/middleware/auth/` (`principals.py`, `tenant.py`)
  extracts the `tenant` claim from the Auth0 JWT custom claims (user
  principals) or matches a machine token's `tenant` claim against the
  `x-agentflow-tenant` header (machine principals; `snc-tenant` is also
  accepted, and both names with different values are rejected), then calls
  `_apply_tenant_context(...)` before the endpoint handler runs.
- **Request-scoped identity.** `agentflow_core/context/tool_context.py`
  keeps parallel ContextVars for bearer token, tenant id, user id,
  agent id, and per-call allowlists (skills, artifacts, knowledge
  bases). Endpoints set them via `_set_request_tool_context(...)`.
- **Run-scoped prompt/runtime context.** `agentflow_core/execution/runtime_context.py`
  defines the typed `RuntimeContext` object passed from endpoint
  preparation into prompt assembly, sub-agent dispatch, and async job
  replay. Async workers serialize it with `to_payload()` and reconstruct it
  with strict `from_payload()` validation; unknown fields fail fast instead
  of being carried through as ad hoc dict keys.
- **Workers and background tasks.** `fire_and_forget` in
  `agentflow_core/utils/async_tasks.py` and `asyncio.create_task` both
  snapshot contextvars at task-creation time (Python 3.11+), so
  tenant continues to resolve inside outbox applies, batch jobs, and
  sub-agent fan-out. The worker loops in `agentflow_core/app/lifespan.py` re-enter
  via `tenant_context(name)` — an async context manager that
  sets and clears safely under exceptions.
- **Not tenant-scoped (and safe).** Python-level registries are
  global because their contents are identical per deployment:
  `AgentFactory` implementations, the `@tool` registry, the prompt
  block registry, the LLM service. Anything *assigned* to an agent or
  customised per tenant lives in the tenant DB: `agent_tools`,
  `agent_subagents`, user-created tools, knowledge bases,
  conversations, artifacts. `TenantToolState` in
  `agentflow_core/tools/registry.py` lazy-loads those per tenant on first access.

Bootstrapping a tenant DB (migrations + agent/tool/KB upsert) runs
via `agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant` during provisioning and
on-demand at first use.

## 4. Prompt assembly

System prompts are composed from named **blocks**, discovered at
import time and registered into a single
`agentflow_core.prompts.block_registry.prompt_block_registry`. Blocks come
from layered sources, all auto-discovered:

- **Static markdown blocks.** `prompts/<name>/PROMPT.md` with YAML
  frontmatter (agents, category, order). Base content packs can provide
  blocks before framework-provided generic blocks in the top-level
  `prompts/` tree.
- **Dynamic blocks.** `prompts/<name>/PROMPT.py` exporting an async
  function decorated with `@prompt_block(name, agent=...)` (defined
  in `agentflow_core/prompts/block_registry.py`). Rendered per request
  with access to tenant context, personalization, and allowlists.
- **Extension blocks.** Same folder shape under a configured
  `AgentFlowExtension.content_root` (see §7).

`PromptBuilder` in `agentflow_core/prompts/builder/prompt_builder.py` assembles
the prompt:

1. `_load_default_blocks()` pulls the agent's default block set via
   `get_agent_blocks(agent_name)` (resolves agent-specific blocks
   declared in each block's frontmatter).
2. `set_selected_blocks(ids)` — caller-supplied override (e.g. a
   tenant prompt configuration). The explicit list is authoritative,
   including its order.
3. `set_block_contents(...)` — per-block content overrides.
4. `build()` renders default selections in canonical `(order, block_id)`
   order, while explicit selections preserve the caller's order.

Prompt composition is blocks-only. Agent and sub-agent create/config/update
requests reject the retired `system_prompt` and `custom_instructions` fields;
custom prompt text must be represented by a selected Prompt Builder block.

`Agent._do()` emits the assembled static Prompt Builder content as the first
system message and a second system message for per-request additions
(datetime, direct-only user context, and request context). User settings
hydrate the direct invocation's `<current_user>` block with escaped identity
and About You fields; delegated children receive neither that block nor
inherited personalization. Parents must pass any relevant facts explicitly.
Response shaping (voice / style / verbosity) is agent-owned: every agent
renders its own configuration as `<response_preferences>`, with per-call
overrides merged through the request context.

The canonical lifetime, placement, persistence, trust-boundary, and consumer
rules for each model-visible context surface are documented in
[`docs/context-surfaces.md`](context-surfaces.md). Add new context sources to
one of those existing surfaces before considering a new abstraction.

## 5. Tool dispatch and approval

`ToolExecutor` in `agentflow_core/agents/tool_executor.py` handles the
set of tool calls the LLM emits each turn.

- **Dispatch.** Each call is scheduled via `asyncio.create_task`; the
  executor fans out then drains a bounded `event_queue:
  asyncio.Queue(maxsize=200)` so events from sibling tasks interleave
  under a monotonic seq counter reparented by the outer context.
- **Concurrency cap.** Shared root/tenant tool admission bounds actual operations
  across dispatch batches and workers; coordination waits do not hold a batch
  permit. See [tool capacity](tool-concurrency.md) for configuration and failure behavior.
- **Lookup.** The tool name is resolved against the agent's
  `ToolManager`, where tools and callable sub-agents are first-class
  entries distinguished by role. Arguments are
  parsed by `parse_tool_input_to_args` in
  `agentflow_core/tool_arguments.py` against the tool's pydantic
  `args_schema`.
- **Non-blocking tools.** Only tools declared with
  `@tool(..., auth="service"|"internal", supports_async=True)` expose
  the framework-owned `blocking` control. A call with
  `blocking=False` is durably persisted via `create_job` in
  `agentflow_core/batch/job_store.py`, records the tool's declared auth and
  async capability for replay validation, emits a START with
  `non_blocking=True`, returns a `{status, task_id, mode:
  "non_blocking"}` stub to the LLM, and runs under
  `process_tool_job` / `process_sub_agent_job`. Background task
  handles surface via `context.custom_metrics` under
  `background_tasks`.
- **Approvals.** Tools declared with `@tool(require_approval=True)`
  (or overridden per-tenant) run through `ApprovalManager` in
  `agentflow_core/tools/approval_manager.py`. The executor emits an
  `APPROVAL_REQUIRED` event and awaits a future resolved by
  `POST /api/v1/approvals/{id}/respond`. Approval events always
  emit regardless of `verbose=False` — they are re-parented to the
  visible container before emission.
- **Cancellation.** `context.cancellation_token` is threaded into
  each tool and sub-agent invocation. Polling tools check it; the
  executor also gates task scheduling on it between siblings.

## 6. Streaming durability

AgentFlow emits events to the client and persists them to the tenant
DB on the same request. Hot-path writes are routed through a
**persistence outbox** so a process crash or SIGKILL mid-stream does
not leave the DB inconsistent with what the user saw.

- **Outbox contract.** `enqueue_outbox(handler_name, payload)` in
  `agentflow_core/outbox_service.py` INSERTs into
  `persistence_outbox` and commits synchronously — once it returns,
  the intent to write is durable. Handlers are registered at import
  time in `agentflow_core/workers/outbox_handlers.py`; unknown names fail
  loudly at enqueue. A caller that already owns a transaction uses
  `enqueue_outbox_in_session` so the source write and its follow-up
  intent commit atomically.
- **Inline apply.** By default `enqueue_outbox` also kicks off a
  `fire_and_forget` `_apply_with_claim` that locks the row
  (`FOR UPDATE SKIP LOCKED`), runs the handler, and deletes the row
  on success. A handler may create a durable downstream job inside
  that claim transaction and return an `OutboxPostCommit` callback.
  The callback is scheduled only after commit and is a latency
  optimization, never the durability mechanism.
- **Worker fallback.** `_run_outbox_worker` in `agentflow_core/app/lifespan.py`
  polls each known tenant every 10s (`poll_tenant` in
  `agentflow_core/workers/outbox_worker.py`), claims any unprocessed rows,
  and retries with exponential backoff capped at one hour. Retries
  use each handler's durable idempotency key. Conversation-part writes
  collide on caller-supplied `part_id`; child-message wakes create a
  deterministic batch job from child job ID plus transcript sequence.
  The batch worker processes that job if the post-commit dispatch never
  ran or the process died.
- **SSE lifecycle.** `create_sse_response` in `agentflow_core/streaming/response.py`
  (slot admission in `agentflow_core/streaming/capacity.py`) enforces SSE connection caps, a 30-minute connection timeout, and graceful
  disconnect handling: on `CancelledError` or `GeneratorExit` the
  handler calls `cancel_call(root_call_id)` and releases the slot
  exactly once. Caps: `MAX_SSE_CONNECTIONS_PER_REPLICA` (default 200) caps concurrent SSE streams in one API process with a local semaphore. `MAX_SSE_CONNECTIONS_FLEET` (default 200) caps them across every replica through the Redis sorted set `agentflow:sse:active_connections`; `MAX_SSE_CONNECTIONS_PER_TENANT` (default 50) and `MAX_SSE_CONNECTIONS_PER_USER` (default 10) are also fleet-wide Redis caps. A stream needs a slot at every level, and a full level returns 503 with `Retry-After: 1`. Zero refuses every new stream. Without reachable Redis, production-like environments refuse new streams (fail closed) and local environments apply only the per-replica cap. `MAX_SSE_CONNECTIONS` is a deprecated alias that sets both the per-replica and the fleet cap; it is honoured for one release and logs a startup warning.
- **Graceful shutdown.** The lifespan teardown calls
  `mark_sse_shutting_down()` first (new slot acquires get 503
  immediately), cancels worker tasks with a 5s per-task timeout,
  drains fire-and-forget tasks for up to 20s, then closes the
  application and the shared HTTP client. Database shutdown first stops new
  managed leases, drains active leases and engine initialization for the
  configured bounded interval, removes registry entries under lock, and then
  disposes their engines outside the lock.

Guarantee: once `enqueue_outbox` returns, the handler will run
at-least-once; combined with idempotent handlers this means any event
the client observed is eventually reflected in the tenant DB.

## 7. Extension story

Each customer-owned module named in `AGENTFLOW_EXTENSION_MODULES` exports one
typed `AgentFlowExtension` descriptor. During Phase 1 startup
(`agentflow_core/bootstrap/startup.py`), AgentFlow validates every descriptor, calls
its explicit code registration callback once, and then discovers its content
root through the same registries used by core.

Agent relationship validation and tenant convergence use the same effective graph: declared sub-agent parents,
extension additions, then explicit exclusions. Multiple roots, multiple parents and nested delegation are supported;
cycles are refused before catalog writes because the agent factory cannot load a cyclic graph. Exclusions can remove
a declared edge before this check. `MainAgent` remains the reserved default entrypoint and availability invariant;
other registered roots do not need that name to parent delegated agents. Only registered `SubAgent` implementations
and user-defined agents can be assigned as children, matching the factory's execution capability; the shared
assignment service enforces this even for callers outside HTTP. Removing an invalid historical link remains allowed.
A content-free installation with a
replaceable default identity is not currently an advertised composition contract.

Migration tasks use descriptor-only discovery and never invoke runtime
registration callbacks. Core owns a deterministic migration plan: the core
lineage first, followed by each configured extension lineage sorted by id.
Extension revisions run in a derived private PostgreSQL schema with their own
`alembic_version` table; readiness verifies every configured lineage. Deployment
and tenant provisioning share the same runner, and a failed lineage blocks later
lineages and catalog bootstrap.

- **Content primitives.** `prompts/`, `artifacts/`, `skills/`, and
  `knowledge_bases/` are folder-per-item; external entity resolvers are
  Python modules under `entity_resolvers/`. New
  entries are discovered automatically. Base content roots live under
  `AGENTFLOW_BASE_CONTENT_PATHS` and load before framework built-ins for named
  content, so they can replace generic prompt, artifact, skill, and KB-template
  defaults by name. Loaded `AgentFlowExtension` descriptors own extension roots,
  which load after the effective base; name collisions are skipped with a WARN log.
  Each content root may contain `prompts/`, `artifacts/`, `skills/`, and
  `knowledge_bases/`, `mentions/`, and `entity_resolvers/` subdirectories; a
  content root that contains `context/resolvers/` fails at startup. Entity
  resolvers are imported for decorator side effects and duplicate resolver
  systems remain invalid. Resolution helpers are in
  `agentflow_core/content_paths.py`.
- **Agents.** Classes decorated with `@agent(...)` or
  `@sub_agent(..., parents=[MAIN_AGENT_NAME])`, registered by the descriptor
  callback via `AgentFactory.register_implementation`.
  Name must match the DB `agents.name` row upserted by
  `agentflow_core/bootstrap/tenant_bootstrap.py`.
- **Tools.** Functions decorated with `@tool(...)`; the descriptor callback
  imports their modules so registration is explicit.
  Tool definitions never name their consumers. Bundled initial assignments live
  in `agentflow_core/bundled/agents/tool_defaults.py`; runtime assignment is an `agent_tools` DB row
  loaded lazily by `TenantToolState` (`agentflow_core/tools/registry.py`).
- **Artifacts.** `artifacts/<type>/ARTIFACT.py` with
  `@artifact(name="...")` registers the artifact type, its
  summarizer, and its teaching prompt;
  `register_cached_tool(tool_name=..., summarizer=fn)` in the same
  file wires a tool's `result_cache` to use that summarizer. An optional strict-positive
  `minimum_items` keeps smaller result sets inline independently of byte thresholds.
  Defaults bootstrap into every tenant's `artifacts` table.
- **Prompt blocks and entity resolvers.** `@prompt_block(name)` in a
  `PROMPT.py`, or `@entity_resolver(system)` under
  `agentflow_core/mention_resolvers/`. Both register at import time.
- **Auth and tenant selection.** Admin/runtime authentication, scope directory,
  scope resolution, and tenant mapping implementations register through the
  typed provider contracts in `agentflow_core.plugins`.
- **Integrations and composition.** Integration manifests, probes, default
  agent-tool and agent-artifact assignments,
  native integration provisioners, scheduled-job specs/handlers, and readiness checks register through
  `agentflow_core.extensions`; startup validates them against the composed agent,
  tool, and artifact catalogs. A native provisioner has one exact owner per
  integration id and exposes only state, install, and connection-test
  operations.
- **HTTP endpoints.** Trusted install-time extensions register `APIRouter`
  instances through `register_api_router`. Each contribution chooses
  the customer-facing `/api/v1` namespace or a fixed machine/provider path
  explicitly. Lifespan startup mounts routers after extension registration and
  rejects duplicate or parameter-equivalent method/path contracts before
  serving traffic.
- **System knowledge bases.** `system_kb(id, name, agents=[...])` in
  `agentflow_core/knowledge/system_kbs.py`; populated into every tenant
  during `bootstrap_tenant`.

See `docs/guides/extensions/` for worked examples and
`.cursor/rules/02-agents-and-tools.mdc` for the full decorator
reference.

The extension contract limits HTTP composition to validated, deterministically
mounted FastAPI routers. It also supports isolated extension migration lineages
and validated scheduled jobs while keeping the migration runner, tenant
bootstrap, worker lifecycle, and readiness orchestration under core ownership.

## 8. Further reading

Background workers, durable jobs and conversation goals are described in [Background execution and goals](async-execution.md).

- `AGENTS.md` (imported by `CLAUDE.md`) — quick start, commands,
  decorator cheat sheet, key files, large-file refactor candidates.
- `README.md` — repo overview and setup.
- `.cursor/rules/00-project-overview.mdc` — directory structure,
  deployment, multi-tenancy summary.
- `.cursor/rules/01-code-conventions.mdc` — imports, formatting,
  security, execution protocol.
- `.cursor/rules/02-agents-and-tools.mdc` — agent roster,
  `AgentFactory`, every decorator, LLM, and skills.
- `.cursor/rules/03-api-and-streaming.mdc` — endpoint files, URL
  patterns, SSE, cancellation, auth.
- `.cursor/rules/04-knowledge-bases.mdc` — RAG pipeline, PGVector,
  document sources, search, KB endpoints.
- `.cursor/rules/05-testing-and-ops.mdc` — test runner, Makefile,
  migrations, Docker, debugging.
- `docs/guides/extensions/` — folder-per-item worked examples.
- `agentflow_core/scripts/inspect_agent.py` — dump an agent's full catalog
  (prompt blocks, tools, skills, artifacts, sub-agents).

Foreground chat and automated follow-ups select persisted root history through
`agentflow_core/agents/root_history.py`. Both propagate rejected history instead of
substituting an empty transcript. New conversations still start with empty history.
Regeneration invalidates the affected checkpoint before rebuilding; follow-ups
remove their own seed input from the same replayed history. Their orchestration
remains distinct for public input admission versus idempotent hidden receipts.
