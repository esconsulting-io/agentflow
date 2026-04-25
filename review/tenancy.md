# Tenant Scoping Audit

Fresh current-tree assessment for AgentFlow production readiness. Scope covered database boundaries, ambient context, caches, file/S3/temp paths, background workers, scheduler paths, observability attributes, and shared mutable state. I did not run large test suites.

## Executive Assessment

AgentFlow's intended isolation model is database-per-tenant plus ambient `ContextVar` routing. That is a workable boundary for a small number of trusted framework entrypoints, and the code has several strong enforcement points: tenant names are normalized before DB URL construction, tenant DB instances are cached by tenant, PGVector refuses to fall back to an unscoped `DATABASE_URL`, S3 uses tenant-specific buckets, and many hot caches are tenant-prefixed.

The architecture is still too implicit for production sign-off. There are two independent tenant context systems: DB routing in `framework.database.connection._current_tenant` and tool/runtime context in `framework.context.tool_context.current_tenant_id`. Auth paths usually set both indirectly, but many framework helpers set only one, and the LLM budget code already contains a mismatch fallback because this divergence exists. The missing primitive is a single `TenantScope` object/context manager that sets DB tenant, tool tenant, user/principal, bearer token, request cache, and observability attributes together and resets all of them with tokens.

Bias toward deletion/simplification: keep database-per-tenant, but delete tenant columns from per-tenant scheduler tables unless they are only metadata; delete global singleton services that retain a tenant DB handle; delete process-global local analysis stores; delete fallback-to-env/database-name tenant resolution from production paths. Require explicit tenant scope at every non-request boundary.

## Prioritized Findings

### P0 - Settings service pins the first tenant DB and reuses it for other tenants

Evidence: `SettingsService.initialize()` stores `self._db = await get_database()` once, and the module-level `get_settings_service()` returns one global instance. Later reads and writes use `self._db` instead of resolving the current tenant DB each call. See `framework/services/settings_service.py:74`, `framework/services/settings_service.py:107`, `framework/services/settings_service.py:137`, `framework/services/settings_service.py:171`, and `framework/services/settings_service.py:221`.

Leak mode: first tenant to instantiate `_settings_service` determines which tenant database backs settings for all subsequent tenants in that process. The cache key is tenant-prefixed, but on cache miss it can read/write the wrong database and then cache that wrong result under the second tenant's key.

Action: localized cleanup with structural significance. Remove `self._db`; call `await get_database()` inside each method, or make the service keyed by tenant. Add a focused two-tenant unit test that initializes under tenant A, switches to tenant B, and verifies B's settings DB methods are called.

### P0 - Vapi call state is process-global and not tenant-scoped

Evidence: `tools/calls/call_state.py` stores all call state in `_store: dict[str, VapiCallState]` keyed only by `vapi_call_id`; the dataclass has no tenant field. Authenticated endpoints `lookup_call_by_phone` and `get_call_status` call `find_active_by_phone(phone_number)` and `get_call(vapi_call_id)` without checking the caller's tenant. See `tools/calls/call_state.py:17`, `tools/calls/call_state.py:21`, `tools/calls/call_state.py:75`, `tools/calls/call_state.py:185`, `app/endpoints/vapi_webhook.py:127`, and `app/endpoints/vapi_webhook.py:139`.

Leak mode: any authenticated tenant that knows or guesses a phone number or Vapi call ID can retrieve another tenant's live call transcript, summary, recording URL, and cost if they share a process. Webhook writes are also unscoped.

Action: structural sign-off. Make call state durable and tenant-scoped, or include tenant in every registration and lookup key. If Vapi webhooks cannot supply tenant directly, maintain a tenant-scoped call registration mapping when the call is created and reject webhook updates for unknown/unmapped call IDs.

### P0 - Ad-hoc data tools use shared local stores across tenants

Evidence: `tools/data/load_data.py` creates one module-global DuckDB connection and defaults to `uploads/.cache/duckdb/agent_analysis.duckdb`; `load_data()` writes table names from caller input plus an index, with no tenant/user/conversation namespace. See `tools/data/load_data.py:36`, `tools/data/load_data.py:50`, `tools/data/load_data.py:104`, and `tools/data/load_data.py:137`. `tools/data/python_runner.py` creates workspaces under `uploads/workspaces/<random>` and also accepts caller-provided `workspace_dir`, with no tenant root enforcement. See `tools/data/python_runner.py:25`, `tools/data/python_runner.py:31`, and `tools/data/python_runner.py:91`.

Leak mode: tenant A can leave tables/files in a process-global analysis store; tenant B can collide with table names, list/read artifacts if tool surface exposes workspace paths, or execute in a caller-supplied workspace outside a tenant root.

Action: structural sign-off. Either remove these tools from production, or require a tenant/user/conversation-scoped workspace root and per-run DuckDB file. Do not accept arbitrary `workspace_dir` from model/tool input in production.

### P1 - Tenant context is split across two ambient systems

Evidence: DB routing uses `_current_tenant` in `framework/database/connection.py:27`; tool/runtime context uses `current_tenant_id` in `framework/context/tool_context.py:15`. `tenant_context()` only sets/resets DB context (`framework/database/connection.py:63`), while `set_full_context()` only sets tool context (`framework/context/tool_context.py:239`). The LLM budget code documents the resulting mismatch and falls back when DB tenant and tool tenant differ (`framework/llm/litellm_service.py:355` and `framework/llm/litellm_service.py:373`).

Leak mode: code that calls DB after only `set_full_context()` can hit `TENANT`/`DATABASE_URL` fallback; code that calls tools/LLM after only `tenant_context()` can lose tenant/user attribution or use default budget behavior. This is not hypothetical; the budget path has explicit mismatch handling.

Action: structural sign-off. Introduce one tenant/request scope primitive, e.g. `async with request_scope(tenant, user, bearer, agent): ...`, that sets DB context, tool context, usage context, request cache, and log/tracing attributes with reset tokens. Deprecate direct `set_current_tenant()` and `set_full_context()` outside that primitive.

### P1 - Scheduler uses a non-existent DB session primitive and duplicated tenant scoping

Evidence: `framework/workers/scheduled_job_worker.py` imports `get_async_session` from `framework.database.connection`, but that function is not defined in `connection.py` based on repo search. The worker also filters `scheduled_jobs WHERE tenant_id = :tenant_id` inside a per-tenant database while lifespan already wraps each poll in `tenant_context(name)`. See `framework/workers/scheduled_job_worker.py:22`, `framework/workers/scheduled_job_worker.py:38`, and `app/lifespan.py:338`.

Leak mode: scheduler likely fails before processing jobs. If a future helper named `get_async_session` is added globally, this code could silently query the wrong boundary because it mixes ambient DB-per-tenant and tenant-id columns. In a database-per-tenant design, `tenant_id` in tenant tables is redundant unless it is only an audit column.

Action: localized cleanup, then structural sign-off. Replace `get_async_session()` with `db = await get_database(); async with db.async_session_factory()`. Decide whether scheduler tables are per-tenant only or global. If per-tenant, remove `tenant_id` predicates/columns from selection logic or enforce `tenant_id == current tenant` as an invariant with tests.

### P1 - Attachment helpers mutate DB tenant context without reset

Evidence: attachment functions set DB tenant directly when a `tenant` argument is provided, but do not restore the previous tenant. Examples: `save_attachment_metadata()` at `framework/attachments/ingestion.py:180`, `get_attachment_metadata()` at `framework/attachments/ingestion.py:224`, `get_attachment_content()` at `framework/attachments/ingestion.py:272`, `search_attachment_files()` at `framework/attachments/ingestion.py:336`, and `delete_attachment()` at `framework/attachments/ingestion.py:398`.

Leak mode: inside normal request paths this usually sets the same tenant auth already set. In reusable/background paths, a helper call can leave the task's DB tenant changed for subsequent DB calls. Because these helpers are low-level and callable by tools, this is exactly where ambient context becomes fragile.

Action: localized cleanup. Replace direct setters with `async with tenant_context(normalized_tenant)` or, better, pass an explicit `db`/`TenantScope`. Preserve and reset the previous context if nested calls are needed.

### P1 - Tenant LLM key resolution takes an explicit tenant but reads the ambient DB

Evidence: `TenantLLMService.get_api_key(tenant_id, provider)` and caches are keyed by the explicit tenant, but `_tenant_uses_custom_keys()` and `_fetch_and_decrypt_tenant_key()` call `await get_database()` from ambient context. See `framework/services/tenant_llm_service.py:69`, `framework/services/tenant_llm_service.py:140`, `framework/services/tenant_llm_service.py:150`, `framework/services/tenant_llm_service.py:203`, and `framework/services/tenant_llm_service.py:220`.

Leak mode: if caller passes tenant B while DB context remains tenant A, BYOK status/key reads come from A and are cached under B. Authenticated endpoints probably set both consistently; background/tool paths are less reliable because of the split context above.

Action: localized cleanup after the scope primitive. Either require `tenant_id == get_current_tenant()` and fail closed, or open the tenant DB explicitly from the tenant argument.

### P2 - Tracing tags tenant too early; stdout JSON logs omit tenant by default

Evidence: `TracingMiddleware` reads tenant before auth dependencies run, so most request spans will not get the tenant tag there (`framework/middleware/tracing_middleware.py:29`). The JSON formatter includes request/conversation/call/agent/tool IDs but not tenant (`framework/logging/enhanced_logger.py:99` through `framework/logging/enhanced_logger.py:134`). The Datadog HTTP handler adds tenant from DB ContextVar later (`framework/logging/enhanced_logger.py:207` and `framework/logging/enhanced_logger.py:234`), but that does not cover normal stdout JSON logs or spans.

Leak mode: not a data leak by itself, but incident response cannot reliably slice logs/traces by tenant. Missing tenant attributes also make it harder to detect cross-tenant anomalies.

Action: localized cleanup. After auth resolves, set tenant/user tags on the active span and include tenant in `EnhancedJSONFormatter` from the unified scope primitive.

## Where Tenancy Is Enforced

- DB names are normalized and validated before URL construction: `framework/database/connection.py:36`.
- Tenant DB URLs are built by replacing the database path with the tenant name or using Aurora env vars: `framework/database/connection.py:97`.
- `get_database()` returns a cached database instance by current tenant and fails if no tenant can be resolved: `framework/database/connection.py:165`.
- Worker loops for batch, scheduled jobs, and expired result-cache cleanup use `tenant_context()` around per-tenant polling: `app/lifespan.py:251`, `app/lifespan.py:309`, and `app/lifespan.py:338`.
- PGVector refuses to create a vector DB without a tenant context or explicit DSN, avoiding fallback to shared `DATABASE_URL`: `framework/knowledge/vectordb/pgvector_db.py:55`.
- Knowledge-base registry cache is tenant-partitioned by current DB tenant: `framework/knowledge/kb_registry.py:23` and `framework/knowledge/kb_registry.py:30`.
- S3 buckets are tenant-specific: `framework/services/s3_service.py:42`, with service instances cached per tenant at `framework/services/s3_service.py:296`.
- Result cache is in the tenant DB and additionally filters by conversation/cache ID: `framework/tools/result_cache.py:53` and `framework/tools/result_cache.py:67`.
- Conversation history cache keys include tenant and conversation ID: `framework/agents/history_rebuilder.py:65`.
- Tenant LLM key caches are keyed by tenant/provider: `framework/services/tenant_llm_service.py:53` and `framework/services/tenant_llm_service.py:203`.

## Places That Could Leak Or Drift

- Any singleton that stores a `db` object is unsafe unless keyed by tenant; `SettingsService` currently does this.
- Any module-global mutable store without tenant in the key is unsafe for tenant-varying data; confirmed for Vapi call state and data-analysis DuckDB/workspaces.
- Any helper that accepts `tenant` and calls `set_current_tenant()` without reset can poison subsequent work in the same task.
- Any code path that sets only DB context or only tool context can diverge attribution, budget enforcement, BYOK, cache keys, and DB routing.
- Any production path that falls back to `TENANT` or `DATABASE_URL` path when no request tenant exists weakens fail-closed behavior. This is useful for local dev, but production should require explicit scope.
- Scheduler logic currently mixes database-per-tenant with `tenant_id` filters and a missing session helper. That boundary needs a single model.

## Proposed Sign-Off Criteria

Structural sign-off:

1. One unified tenant/request scope primitive exists and is mandatory for request handlers, workers, scheduler jobs, webhooks, and fire-and-forget tasks.
2. No tenant-varying singleton keeps a DB handle. Services resolve DB per call or are tenant-keyed.
3. All process-global mutable state is either tenant-agnostic by construction or keyed by tenant with bounded eviction.
4. Production DB access fails closed when tenant scope is missing; local fallback remains behind an explicit dev flag.
5. File and temp roots are tenant/user/run scoped; arbitrary model-provided workspace paths are removed from production tools.

Localized cleanup:

1. Fix `SettingsService` DB pinning.
2. Scope or persist Vapi call state by tenant.
3. Replace attachment helper context mutation with scoped reset.
4. Fix scheduled job DB session access and remove/validate redundant tenant columns.
5. Add tenant to stdout JSON logs and set span tenant after auth.

## Bottom Line

Database-per-tenant is the right coarse isolation boundary for AgentFlow because it removes most query-level tenant filters from application code. The current implementation is not ready for structural sign-off because tenant scope is ambient, duplicated, and easy to partially set. The highest-value simplification is to make tenant scope explicit at the boundary and impossible to split internally.
