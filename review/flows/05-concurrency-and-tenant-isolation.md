# Flow 05: Concurrency And Tenant Isolation

## Holistic Read

The core isolation primitive is database-per-tenant selected by a `ContextVar`, and that is the right high-level primitive for this codebase. `tenant_context()` is used in worker fan-out, PGVector refuses to construct without a tenant or explicit DSN, and request-dedup keys include tenant. That is a strong production shape.

The main weakness is lifecycle hygiene around contextvars. Several request handlers set tenant/tool context but do not consistently reset it at route completion. Contextvars are task-local, so this is usually contained, but fire-and-forget tasks intentionally inherit context. The safer primitive is a request-scoped context manager that sets both database tenant and tool context and always resets them.

## Scenario

Three requests arrive at the same time:

- User A in tenant `acme` streams a chat turn with `conversation_id=c1`, `message_id=m1`, and selected KBs.
- The browser retries the same `acme/c1/m1` request during the stream.
- User B in tenant `globex` uploads an attachment and starts a separate chat turn while workers poll background jobs for both tenants.

## Code Path

1. Auth resolves the principal and sets tenant DB context. User auth verifies JWT expiry/signature, then `_build_user_principal()` applies tenant context; machine auth validates token tenant against `snc-tenant` and applies the same tenant context (`framework/middleware/auth0_middleware.py:375`, `framework/middleware/auth0_middleware.py:392`, `framework/middleware/auth0_middleware.py:790`).
2. Public chat acquires a request lock keyed by `(tenant, conversation_id, message_id)` before expensive work (`app/endpoints/execution.py:424` and `framework/utils/request_dedup.py:64`).
3. Chat sets tool context, loads settings and agent in parallel, and stores request-scoped resource allowlists in a contextvar-backed cache (`app/endpoints/execution.py:130`, `app/endpoints/request_context.py:9`, `framework/context/tool_context.py:145`).
4. Conversation creation/history rebuild, attachments, context refs, KB search, prompt blocks, archival memory, and settings load run concurrently via `asyncio.gather()` (`app/endpoints/execution.py:623`).
5. Conversation sequencing uses an atomic DB reservation before persisting the user message (`app/endpoints/execution.py:716`, `framework/services/conversation_service.py:197`).
6. Tenant DB instances are cached per tenant with per-tenant init locks (`framework/database/connection.py:27`, `framework/database/connection.py:196`).
7. PGVector pools are cached per DSN and event loop, so `acme` and `globex` get separate pools because their tenant DSNs differ (`framework/knowledge/vectordb/pgvector_db.py:32` and `framework/knowledge/vectordb/pgvector_db.py:127`).
8. Lifespan workers fan out across known tenants with `tenant_context(name)` in each child task (`app/lifespan.py:243`, `app/lifespan.py:338`).
9. Outbox drain uses `FOR UPDATE SKIP LOCKED` to coordinate concurrent workers (`framework/services/outbox_service.py:226`).

## State / Data Transitions

- Auth token claims/cache become `Auth0User`, and `tenant_name` becomes the DB routing key.
- `get_database()` maps the current tenant to a tenant-specific SQLAlchemy engine. If no tenant is present, it falls back to `TENANT` or the DB URL path for local/dev convenience (`framework/database/connection.py:165`).
- Request-dedup state is `agentflow_request_lock:{tenant}:{conversation_id}:{message_id}` in Redis or local fallback (`framework/utils/request_dedup.py:64`).
- Streaming requests hold the lock until the event generator closes; non-streaming releases immediately after collection (`app/endpoints/execution.py:771` and `app/endpoints/execution.py:802`).
- Fire-and-forget tasks keep strong references and inherit current context at `asyncio.create_task()` time (`framework/utils/async_tasks.py:20`).
- Worker loops discover tenants from initialized DB instances, `TENANT_NAMES`, and default env/DB URL (`app/lifespan.py:187`).

## Failure Behavior

- Duplicate same-tenant chat submissions with the same conversation/message IDs return HTTP 409 (`app/endpoints/execution.py:433`).
- Redis request-dedup failure falls back to process-local locks, which is best-effort only across multiple workers (`framework/utils/request_dedup.py:192`).
- Tenant DB initialization is serialized per tenant to avoid duplicate engine construction (`framework/database/connection.py:196`).
- Worker tenant polling catches per-tenant failures so one tenant does not stop the outer loop (`app/lifespan.py:259`, `app/lifespan.py:344`).
- Outbox rows that fail are parked with retry metadata rather than deleted (`framework/services/outbox_service.py:274`).

## Issues Found

1. **Public request contexts are set without route-level reset.** `set_request_tool_context()` sets bearer, tenant, and user context (`app/endpoints/request_context.py:18`), but `chat_with_agent()` has no final `clear_context()` / `set_current_tenant(None)` after public requests. Journey endpoints do clear in `finally` (`app/endpoints/journey_webhook.py:738`). The risk is low under normal ASGI task isolation but higher for inherited background tasks and unusual test/client reuse.

2. **Attachment upload sets tenant context directly and never resets it.** `upload_universal_attachment()` calls `set_current_tenant(current_user.tenant_name)` when `conversation_id` is provided (`app/endpoints/attachments.py:509`) and has no `finally`. This is exactly the pattern `tenant_context()` was created to avoid.

3. **Worker tenant discovery can miss cold tenants.** `_get_all_tenant_names()` only sees tenants initialized by HTTP traffic, `TENANT_NAMES`, or a default env/DB URL tenant (`app/lifespan.py:187`). In a worker-only deployment without complete `TENANT_NAMES`, scheduled jobs and background queues for quiet tenants are never polled.

4. **Request-dedup fallback is not cluster-safe.** The code documents this (`framework/utils/request_dedup.py:19`). In production, Redis unavailability plus multiple web workers can double-run LLM calls despite local fallback.

5. **Tenant-scoped caches need explicit invalidation discipline.** Tool registry state is keyed by `get_current_tenant() or "_default"` (`framework/registry.py:469`). If a caller misses tenant context, it can populate or read `_default` state. Most production paths set tenant, but a fail-closed guard would be safer than a default bucket for tenant-sensitive registries.

## Proposed Fixes

- Add a shared async context manager for endpoint execution that sets database tenant plus tool context and resets both in `finally`; migrate public chat, tool execution, artifact scheduling, prompts, attachments, and internal endpoints to use it.
- Replace direct `set_current_tenant()` in route code with `tenant_context()` or the combined context manager.
- Require explicit tenant inventory for worker-only production (`TENANT_NAMES` or a central tenant catalog query) and warn/error on `WORKER_MODE=worker` with no tenant source.
- Treat Redis as required for horizontally scaled LLM entry points, or expose a startup readiness check that fails when Redis-backed dedup is unavailable in production.
- Fail closed in tenant-sensitive registries when no tenant context exists outside tests/dev, instead of using `_default`.
