# Flow 06: Background Auth And Scheduler

## Holistic Read

There are two background models in the tree: durable tenant workers that poll database rows, and internal machine-auth endpoints invoked by external systems. Both are appropriate primitives, but they are not fully unified. Durable work should be claimed with DB-level idempotency and tenant context; external callbacks should use machine principals with strict tenant/user binding. The journey scheduled-task endpoint follows that boundary well. The in-process scheduled-job worker currently has a startup-breaking import issue and should be hardened before production.

## Scenario

A user creates a scheduled task artifact that Journey later triggers via `/internal/journey/scheduled-task` with a machine token. At the same time, AgentFlow's own worker loop polls durable scheduled jobs such as account summary refresh, and background async tool jobs continue after a chat response.

## Code Path

1. Machine auth is accepted only through `get_current_principal()`, which first tries user verification, then machine verification. Machine JWTs must be client-credentials-shaped, unexpired, signed for the configured issuer/audience, and optionally include a required scope (`framework/middleware/auth0_middleware.py:231` and `framework/middleware/auth0_middleware.py:270`).
2. Machine requests must include `snc-tenant` and `snc-userid`; the token tenant claim must match the header (`framework/middleware/auth0_middleware.py:392`).
3. Internal endpoints call `require_machine_principal()` before running (`app/endpoints/principal_guards.py:8`, `app/endpoints/journey_webhook.py:566`, `app/endpoints/execution.py:851`).
4. Journey scheduled task validates payload tenant/user against the authenticated machine principal, sets tenant and tool context without a bearer token, loads the conversation and agent, reserves sequence numbers, writes a hidden user message part, rebuilds history, and runs the agent with a fixed call ID derived from `executionKey` (`app/endpoints/journey_webhook.py:570`, `app/endpoints/journey_webhook.py:603`, `app/endpoints/journey_webhook.py:623`).
5. Idempotency for scheduled task callbacks checks for existing parts by derived call ID and returns `already_processed` / `in_progress` without rerunning (`app/endpoints/journey_webhook.py:624`).
6. Lifespan starts background workers depending on `WORKER_MODE`, including batch jobs, stale call cleanup, expired cache cleanup, scheduled jobs, and outbox (`app/lifespan.py:57`).
7. Scheduled jobs poll each known tenant, query active due rows, create an execution row with `ON CONFLICT (execution_key) DO NOTHING`, advance `next_run_at` before handler execution, and mark execution completed/failed (`framework/workers/scheduled_job_worker.py:38`, `framework/workers/scheduled_job_worker.py:54`, `framework/workers/scheduled_job_worker.py:151`).
8. Batch async jobs are dispatched as background tasks from the tenant worker and then mark processing, save results, finalize execution parts, trigger follow-ups, and deregister cancellation tokens (`framework/workers/batch_worker.py:121`, `framework/batch/processor.py:847`).
9. Fire-and-forget route-local work is tracked and drained on shutdown (`framework/utils/async_tasks.py:20`, `app/lifespan.py:111`).

## State / Data Transitions

- User/machine JWT becomes `Auth0User.principal_type`, tenant DB context, and usage attribution (`framework/middleware/auth0_middleware.py:349`).
- Machine tool context intentionally has `bearer_token=None`, so downstream tools cannot accidentally reuse the machine JWT as a user bearer token (`app/endpoints/request_context.py:15`).
- Scheduled-task payload becomes a hidden conversation user part with `trigger_type`, `scheduled_task_id`, and `execution_key` metadata (`app/endpoints/journey_webhook.py:653`).
- Scheduled jobs move from `scheduled_jobs.next_run_at <= now()` to `scheduled_job_executions(status='running')`, then `completed` or `failed` (`framework/workers/scheduled_job_worker.py:54`).
- Background async jobs move `queued -> processing -> completed/failed/cancelled` through `batch_jobs` and associated execution parts (`framework/batch/job_store.py:139`, `framework/batch/processor.py:914`).

## Failure Behavior

- Expired user and machine tokens fail closed with HTTP 401 (`framework/middleware/auth0_middleware.py:251`, `framework/middleware/auth0_middleware.py:300`).
- Machine token type/scope/tenant mismatches fail with HTTP 403 (`framework/middleware/auth0_middleware.py:264`, `framework/middleware/auth0_middleware.py:406`).
- Journey scheduled-task agent timeout returns a structured `success=False` response, and the endpoint clears context in `finally` (`app/endpoints/journey_webhook.py:720`, `app/endpoints/journey_webhook.py:738`).
- Scheduled job handler timeout records a failed execution and job error (`framework/workers/scheduled_job_worker.py:160`).
- Batch async job cancellation/timeout saves a failed result and finalizes state (`framework/batch/processor.py:915`, `framework/batch/processor.py:924`).
- Shutdown cancels worker loops, drains tracked fire-and-forget tasks, then closes application services and HTTP clients (`app/lifespan.py:96`, `app/lifespan.py:122`).

## Issues Found

1. **Scheduled-job worker cannot import its DB session helper.** `framework/workers/scheduled_job_worker.py:22` imports `get_async_session` from `framework.database.connection`, but that module does not define or export it (`framework/database/connection.py:241`). Because `_run_scheduled_job_worker()` imports `poll_tenant` when the task starts (`app/lifespan.py:320`), the scheduled-job worker will fail immediately at runtime.

2. **Scheduled job claiming is not atomic enough across replicas.** `_get_due_jobs()` reads due jobs without locking (`framework/workers/scheduled_job_worker.py:38`), then `_create_execution()` dedupes only by `execution_key = job_id:YYYYMMDDTHHMM` (`framework/workers/scheduled_job_worker.py:145`). Two replicas can both read the same due job; one wins the execution row and the other skips. That prevents double execution, but only at minute granularity and only if the DB unique constraint exists. A job due twice within a minute or delayed retry behavior can be collapsed unintentionally.

3. **`next_run_at` advances before handler success.** This is intentional to prevent concurrent reruns (`framework/workers/scheduled_job_worker.py:151`), but it means transient failures skip the missed run rather than retrying the same due occurrence. That may be fine for refresh jobs, but not for user-visible scheduled tasks.

4. **Worker tenant inventory is fragile for scheduled work.** `_run_scheduled_job_worker()` only polls tenants discovered by `_get_all_tenant_names()` (`app/lifespan.py:332`). If a tenant has due scheduled rows but has not initialized in this process and is absent from `TENANT_NAMES`, it is invisible.

5. **Public/internal machine boundary is good, but tool capability under machine auth is implicit.** `set_request_tool_context()` strips bearer tokens for machine principals (`app/endpoints/request_context.py:15`), but tools that use `tenant_id/user_id` only may still perform user-scoped actions as `snc-userid`. That is probably intended for Journey, but sensitive tools should declare whether machine-origin execution is allowed.

## Proposed Fixes

- Add and export a real `get_async_session()` helper in `framework.database.connection`, or change scheduled-job worker/handlers to use `db = await get_database(); async with db.async_session_factory()`.
- Replace scheduled job polling with an atomic claim query: `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED) RETURNING ...`, similar to scheduled wakeups (`framework/scheduling/store.py:152`).
- Store a per-occurrence execution key based on the claimed `next_run_at` timestamp, not current wall-clock minute, and add a verified unique constraint on `(job_id, scheduled_for)` or equivalent.
- Split scheduler policy by job kind: best-effort periodic refresh jobs can advance before execution, but user-visible jobs should retry the same occurrence with backoff until terminal.
- Require explicit tenant inventory for worker-only scheduler deployments and make readiness fail when no tenants are configured.
- Add a tool/capability policy check for machine-origin agent runs so machine auth cannot invoke tools that require an end-user bearer token or interactive consent.
