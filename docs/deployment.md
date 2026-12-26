# AgentFlow Deployment Guide

This guide covers running AgentFlow locally, in Docker, and as a
multi-process container deployment. There is no `agentflow db upgrade` CLI in this backend repo; use
the Make targets and scripts below.

## Shared Core alpha delivery

Hosted deployments share the Core releases published from `main` by the Release cut workflow. An extensions pin selects the package for each deployment. The release instructions cover lineage checks, compatibility evidence, publication and adoption. [Releases](../AGENTS.md#releases)

## Local Full Stack

1. Install Python 3.11, `uv`, and Docker.
2. Create env:

   ```bash
   cp .env.sample .env
   ```

3. Set these required Docker Compose values in `.env`:

   ```bash
   OPENAI_API_KEY=sk-proj-...
   DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
   DEV_AUTH_BYPASS=true
   DEV_TENANT_NAME=agentflow
   TENANT=agentflow
   TENANT_NAMES=agentflow
   PREWARM_TENANTS=agentflow
   ENCRYPTION_KEY=...   # openssl rand -hex 32; needed to save tenant secrets
   ```

   Docker Compose points the API at its Redis service. A host-run server also
   needs `REDIS_URL=redis://localhost:6379/0`: budget admission is fail-closed,
   so every LLM request is refused with `503` until Redis is reachable.

4. Migrate the database, then start Redis and the hot-reload API (the API refuses to
   start against an unmigrated tenant database):

   ```bash
   make db-migrate-docker
   make dev-db
   make health
   make doctor
   ```

   `make doctor` probes `http://localhost:8001` by default because the dev
   container publishes the API on that port. Override with
   `DOCTOR_BASE_URL=http://localhost:8000 make doctor` for the production
   container or a host-run server.

5. Use these probes:

   ```bash
   curl http://localhost:8001/health  # liveness
   curl http://localhost:8001/ready   # readiness, requires DB
   open http://localhost:8001/docs
   ```

6. Send a first chat: see [Send Your First Chat](../README.md#send-your-first-chat) in the README.

Each tenant database owns its accounting. With a single bound tenant, `/ready`
checks the Core and installed extension migration heads in that database. In a
fleet, the tenant migration task records the verified heads in PostgreSQL's
cluster catalog for each business database. Run the task for every tenant
before starting the new image, including databases already at head that need
their first receipt. The migration role needs permission to set database
configuration for these databases. Configure an explicit business-tenant roster
to make a missing member fail readiness. Without a roster, readiness covers
registered business databases visible to the configured cluster connection.

Fleet probes read the catalog once and return `503` if a required migration
receipt is missing or behind. A worker checks the actual tenant schema before
opening its first pool for that database. Startup and pre-warm checks must also
pass before `/ready` returns `200`. Prices come from the code-owned catalog.

### Code-owned standard pricing

Future attempts use reviewed JSON prices from `agentflow_core/llm/catalog/models.json`,
`agentflow_core/llm/catalog/operations.json`, and registered code-owned extension ModelSpecs.
Custom/scope-bound price selection, the rate-card importer, runtime refresh/rollback,
and pricing-store readiness are removed. No pricing database or LiteLLM rate fallback
is consulted. Existing `scope_bound` and `unconfigured` markers do not select a price
and do not require a tenant re-save. Stored billing identities and historical rate cards
are retained as history.

The LLM configuration API accepts only the optional constant `standard_list`; it no longer
allows selecting custom prices. All configuration responses report `standard_list`.
OpenRouter and xAI chat still require exact provider receipts for actual spend; a JSON
estimate is never substituted for a missing receipt. xAI TTS uses the reviewed JSON
character rate and the provider's character count.

Missing reviewed prices fail closed. The operation catalog currently covers the three
OpenAI embedding models and xAI TTS. Titan embedding and rerank models have no reviewed
operation price and are unavailable. Add exact prices, units, provenance and tests through
review before enabling them; do not copy a live LiteLLM price map into runtime state.

## Health/Docs-Only Mode

Use this only to inspect imports, `/health`, or OpenAPI without a database.
It is not an agent runtime.

```bash
uv sync --locked
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn agentflow_core.main:app --reload --port 8000 --log-config agentflow_core/config/uvicorn_logging.json
```

`/health` returns `200` and `/ready` returns `503` with reason `database not configured`, so a load balancer never
routes traffic to such a replica. Do not run migrations or deployment jobs in this mode. Migration commands fail
when `DATABASE_URL` is missing unless `AGENTFLOW_ALLOW_NO_DATABASE=true` is set.

## Docker vs Host Database URLs

Use the container hostname from inside Docker Compose:

```text
postgresql://postgres:postgres@postgres:5432/agentflow
```

Use localhost for host-run scripts:

```text
postgresql://postgres:postgres@localhost:5432/agentflow
```

If your `.env` contains the Docker URL, prefer Docker commands such as
`make db-migrate-docker`. If you run Python scripts directly from your laptop,
override the URL for that command:

```bash
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python agentflow_core/scripts/db_migrate.py
```

## Production Deployments

AgentFlow ships as one Docker image (`Dockerfile`). Your deployment tooling
owns the infrastructure; this repository does not. A rollout has these steps:

1. Build the image from this repository (or publish it with
   `.github/workflows/publish-image.yml` in a repository configured for it).
2. Run the tenant-aware migration task from the same image:
   `python agentflow_core/scripts/migrate_tenants.py`. Use a strict-maintenance rollout (stop
   the API and worker services, migrate, then start the new image) unless every
   migration in the image is safe against the running revision; destructive
   migrations always require it.
3. Start the API and worker services with explicit `WORKER_MODE` values (see
   [Process roles](#process-roles)).
4. Smoke-test `/health`, `/ready`, and a versioned API route after rollout.

### Recommended production settings

Set these in addition to the required rows of the [environment matrix](#environment-matrix). `.env.sample` documents
every setting.

| Setting | Why |
|---|---|
| `ENVIRONMENT=production` | Turns on production checks and, unless `AGENTFLOW_ENABLE_PUBLIC_DOCS=true`, keeps the OpenAPI pages private. |
| `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS`, `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` | Trusted token issuers; see [Authentication](authentication.md). |
| `LLM_RATE_LIMIT_RPM_PER_TENANT=120`, `LLM_RATE_LIMIT_RPM_PER_USER=30` | Starting limits for outbound LLM requests per minute. Both limits are off when unset. |
| `DD_LLMOBS_CAPTURE_CONTENT=false` | The default. Keeps raw prompts and tool content out of Datadog traces. |

### Exact execution-spend cutover checks

Revisions `0211_exact_provider_cost_precision` and `0212_execution_charges` are
a strict cutover, not a rolling-compatible expand phase. Revision 0211 only
widens cost columns to exact, unconstrained numeric values. Revision 0212 adds
the exact-accounting columns and the `NOT VALID` contract-envelope constraint,
after backfilling budget attribution onto every historical usage row itself,
set-based and under locks on both usage append paths. Never query those
columns or that constraint before 0212 has been applied.

Use this order for every tenant database. Steps 1 and 2 are the quiesce-and-drain
phase before the tenant-aware migration task; keep traffic closed from step 1
through the postflight:

1. Stop old API replicas so no producer can enqueue more legacy usage.
2. Keep the old worker running only long enough to drain legacy
   `record_llm_usage` items, then stop every old worker replica.
3. Run the pre-0211 drain check below. Do not continue until the queued count
   is zero: a queued pre-cutover write cannot be rewritten in place and would
   violate the envelope constraint after 0212, so it must drain through the
   old worker first. Historical rows are not a blocker — 0212 attributes them.
4. Apply 0211 and 0212. Revision 0212 repeats the drain check while holding
   table locks and refuses the cutover if queued work appeared after the
   preflight.
5. Run the post-0212 checks below before starting the new API and worker tasks.
6. Start the new tasks together, then repeat the contract-envelope query to
   verify that new rows use contract version 1.

The pre-0211 drain check uses only columns that already exist before 0212:

```sql
SELECT COUNT(*) AS queued_usage_writes_requiring_drain
FROM persistence_outbox
WHERE handler = 'record_llm_usage'
  AND (
    payload->>'accounting_contract_version' IS DISTINCT FROM '1'
    OR usage_budget_subject_key IS NULL
  );
```

A nonzero result is a deployment blocker. Finish the drain; do not rewrite
outbox evidence in place. After the count is zero, run the tenant-aware
migration task through 0212. Once it succeeds, confirm that every
cost column reports NULL precision and scale:

```sql
SELECT table_name, column_name, numeric_precision, numeric_scale
FROM information_schema.columns
WHERE table_name IN (
    'llm_usage_events', 'persistence_outbox', 'conversations',
    'budget_monthly_balances', 'budget_operations',
    'budget_operation_counters', 'budget_counter_events',
    'usage_daily_rollups'
)
  AND column_name LIKE '%cost_usd'
ORDER BY table_name, column_name;
```

Never run the remaining checks until 0212 succeeds. Then verify its columns,
constraint state, and preserved historical envelope:

```sql
SELECT column_name, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 'llm_usage_events'
  AND column_name IN (
    'accounting_contract_version', 'usage_event_digest',
    'billable_line_items', 'charge_source', 'charge_currency',
    'charge_digest', 'charge_source_reference', 'installation_id',
    'billing_scope_id', 'credential_version_id', 'rate_card_id'
  )
ORDER BY column_name;

SELECT conname, convalidated
FROM pg_constraint
WHERE conrelid = 'llm_usage_events'::regclass
  AND conname = 'llm_usage_events_execution_charge_envelope_check';

SELECT accounting_contract_version, success, COUNT(*)
FROM llm_usage_events
GROUP BY accounting_contract_version, success
ORDER BY accounting_contract_version NULLS FIRST, success;
```

The contract constraint must exist with `convalidated = false`; `NOT VALID`
preserves historical rows while still rejecting every new insert or update
whose exact-accounting envelope is not contract version 1. Immediately after
the migration, historical rows may still have a NULL contract version. After
the new tasks start, only newly persisted rows are expected to add version-1
counts. A future contract migration must be a separate reviewed change.

The precision check is intentionally separate from the 0212 accounting checks:
0211 owns numeric precision, while 0212 owns the accounting envelope. Both are
post-migration verification; neither changes the preflight ordering.

Also inspect parked provider dispatch evidence:

```sql
SELECT id, payload->>'usage_event_key' AS usage_event_key,
       payload->>'phase' AS phase, attempts, last_error, next_retry_at
FROM persistence_outbox
WHERE handler = 'provider_dispatch_attempt'
  AND payload->>'phase' = 'dispatchable'
ORDER BY created_at;
```

At revision 0212 these rows represent unresolved post-dispatch outcomes. Before
the 0388 cutover, reconcile any outstanding historical reservations. In the
current funder ledger the worker settles unknown outcomes after 24 hours at
the reserved ceiling, marks the charge as estimated, and preserves the original
evidence. A later authoritative receipt produces a linked adjustment.

`publish-image.yml` can hand the exact image tag it pushed to a separate
deployment workflow. It dispatches that workflow with `WORKFLOW_DISPATCH_TOKEN`
from the selected GitHub environment.

### Process roles

Every non-local process must set `WORKER_MODE` explicitly. The accepted roles
use the same application image and entrypoint:

| Role | HTTP server | Durable worker loops | Intended deployment |
|---|---:|---:|---|
| `web` | Yes | No | Each API replica in a multi-replica service. |
| `worker` | Yes, for probes | Yes | A dedicated background-worker service. Do not register it for application traffic. |
| `both` | Yes | Yes | An intentionally combined single-replica deployment. |

`WORKER_CONCURRENCY` controls concurrent tenant polls within each polling loop and defaults to `5`.
It must be a positive integer; zero previously stranded every tenant behind a semaphore with no permits and now
fails startup validation. Choose `WORKER_MODE=web` for a process without pollers. Background job execution capacity
continues to use its separate batch-worker capacity settings.

Omitting `WORKER_MODE` defaults to `both` only when `ENVIRONMENT` is `dev`,
`development`, `test`, `testing`, or `local`. All other environments fail
startup before shared services or background work initialize. This prevents a
scaled API service from silently multiplying batch, cleanup, scheduled-job,
outbox, and token-refresh loops. It also avoids the opposite unsafe default:
silently choosing `web` would strand work in an existing single-replica
installation.

Before rolling out this contract, set every API task definition to
`WORKER_MODE=web` and every dedicated worker task definition to
`WORKER_MODE=worker`. Existing non-local single-replica installations must set
`WORKER_MODE=both` before deploying the new image. Confirm each process through
the structured `application.process_role.resolved` startup event and verify that
only the intended worker service reports `background_workers_enabled=true`.
The resolved role is also retained on application state for internal
diagnostics. Health and readiness responses intentionally remain limited to
their existing stable probe contracts; deployment role is configuration and
startup state, not a liveness or readiness condition.

If a multi-replica deployment does not yet have a dedicated general worker
service, its safe first rollout is to set `WORKER_MODE=both` explicitly on the
existing API task definition. That preserves processing while making the
duplicate-loop risk visible; it does not solve the duplication. Provision a
dedicated service from the same image and entrypoint with `WORKER_MODE=worker`,
verify it is draining work, and only then change the API service to
`WORKER_MODE=web`. The dedicated Slack Socket Mode worker is a separate process
and does not replace this general lifecycle worker.

This is a configuration-only rollout with no schema or worker-internal change.
Rollback by restoring the previous image; keep the explicit role variables in
place because all three values are backward compatible. If an unconfigured
non-local process fails startup, set its intended role and restart it rather
than temporarily restoring the ambiguous default.

### Tenant Provisioning

Provision a new tenant by running this command in a migration task built from
the active application image:

```text
python -m agentflow_core.database.tenant_provisioning <tenant>
```

That command creates and hardens the tenant S3 bucket, creates the PostgreSQL
database, runs Alembic migrations, and bootstraps system data. It does not
restart application services. Tenant bootstrap does not require an Auth0
Management API client or an AgentFlow machine token; Auth0 organization setup
and membership remain separate identity-plane operations.

This repository has no workflow for it. Run the command from the tooling that
owns your infrastructure.

### Revision 0169 claim-fencing deployment

Revision `0169_batch_job_claim_fencing` requires `strict-maintenance`; it is not
compatible with a rolling migration. Before the tenant-aware migration task
starts, both application services and every other API, worker, scheduler, or
administrative process capable of writing `batch_jobs` must be stopped. Run the
revision's preflight queries after writer shutdown and its postflight queries
before reopening traffic; the executable SQL and expected results are documented in
`docs/processing-ownership.md`.

After any tenant has applied revision `0169`, do not roll that tenant back to an
older AgentFlow image and do not invoke Alembic downgrade. Older code cannot
satisfy the typed processing-claim constraint, and removing the fence would
restore stale-worker writes. If rollout fails after migration, keep writers
stopped and deploy a forward fix; restoring both the pre-migration database
backup and the matching older image is the only full rollback.

### Revision 0183 provider-poll-fencing deployment

Revision `0183_provider_batch_poll_fencing` also requires `strict-maintenance`.
The migration is additive and preserves every submitted provider job, but a
worker from an older image does not recognize provider-poll leases and must not
overlap a worker from the new image. Stop every batch worker before applying the
migration, then promote the new API and worker task definitions together.

Do not roll an individual worker back to an older image while revision `0183`
is applied. A full database downgrade is supported only while all writers are
stopped and no submitted provider job owns a poll lease; the migration refuses
to downgrade until that drain condition is true. Pending submitted jobs remain
intact and can be claimed after either the forward rollout or a coordinated
downgrade.

### Revisions 0203 and later are one-way

Revision `0203_collapse_legacy_agent_lab_lane_origin` rewrites legacy lane
metadata into the canonical Agent Lab session schema and its `downgrade()`
raises unconditionally — there is no drain condition that makes it succeed.
That makes every revision from `0203` onward one-way as a block: several of
them have a conditional downgrade of their own, but Alembic cannot walk past
`0203` to reach an earlier revision.

Once a tenant has applied `0203`, restoring the pre-migration database backup
together with the matching older image is the only reverse path. Do not invoke
Alembic downgrade and do not roll that tenant back to an older AgentFlow image
on the migrated database. If rollout fails, keep writers stopped and deploy a
forward fix.

### Revision 0211 widens the month-spend counter with the ledger

Revision `0211_exact_provider_cost_precision` drops the fixed decimal scale on
every cost column, including `tenant_month_spend.total_cost_usd`. The counter is
maintained by an `AFTER INSERT` trigger that copies `llm_usage_events.
total_cost_usd` straight across, so widening the ledger without widening the
counter would let PostgreSQL silently round any cost carrying more than eight
decimal places on the way into the counter — the ledger and the counter would
then disagree, with nothing raised. Both move in the same revision; no operator
action is required.

### Revision 0213 BYO pricing-authorization rollout

Revision `0213_byo_pricing_authorization` adds
`llm_configurations.pricing_authorization` and backfills every pre-existing row
to `standard_list`, which is what those configurations already did: before the
column existed a stored BYO configuration was validated and priced from the
published model catalog alone. No re-save is required, and tenants keep billing
at the same published rates across the rollout.

The column remains retained migration history. Current code treats all prior markers
as standard pricing for future attempts; it neither reuses custom rates nor reprices
historical attempts. No configuration backfill is required for this cutover.

### Revision 0209 message-count field removal

Revision `0209_remove_max_conversation_messages` requires
`strict-maintenance`. It drops a column selected and written by older AgentFlow
images, so stop every API, worker, scheduler, and administrative process before
running migrations. Promote only the matching image after every tenant reaches
the revision; do not use `compatible` mode.

Do not roll an individual process back to an older image after revision `0209`
is applied. The removed per-agent values cannot be reconstructed, so the
migration refuses to downgrade. A full rollback requires restoring the
pre-migration database backup together with the matching older image while all
writers remain stopped.

### Queued runtime-scope snapshot rollout

Queued work now stores the originating runtime provider, verified scope path,
effective config, and runtime context. Workers require that snapshot and restore
it onto the internal proxy principal. A job without the field fails closed;
there is no safe backfill because the original selected path and policy cannot
be recovered from the tenant or conversation partition.

Roll out readers first. Deploy workers that require and apply
`runtime_scope_snapshot` while writers still omit it, then allow legacy queued
jobs to fail or remove them. After every worker has the reader, deploy writers
that persist the snapshot and verify no old worker remains before admitting
new scoped jobs. This prevents an older worker from silently dropping the
snapshot from a newly queued job. The same rule applies to delayed sleep-time
maintenance: each new maintenance claim pins its runtime scope snapshot in the
progress row, and restart recovery only schedules rows with an explicitly
recorded snapshot. Existing progress rows have no trustworthy snapshot and stay
ineligible for restart recovery; no path or policy is inferred from a null
conversation partition.

### First-deploy wave for the context-ledger stack

The context-ledger stack that ships with revision `0209` changes two persisted
runtime shapes without a migration. Nothing is dropped or rewritten in advance,
so both shapes are converted lazily and produce a one-time fleet-wide wave on
the first deploy. Both waves are per conversation, self-resolving, and need no
operator action; plan capacity and alert thresholds around them. The design
records are D5 and D7 in `docs/context-ledger-decisions.md`.

**Checkpoint invalidation wave.** `MemoryCheckpoint` now carries a
`MemoryCheckpointFingerprint` (summary model, prompt version, compaction
adapter, compaction mode, retention policy, schema version). Checkpoints
written by an older image have no fingerprint field, so it loads as `None` and
that revision's checkpoint compatibility check rejects them. Two costs follow, both scoped
to conversations that had already compacted before the deploy:

- Every request for such a conversation loses the windowed-parts fast path.
  `_resolve_checkpoint_window` returns no window, so history is rebuilt from
  the full conversation-parts history instead of from `covered_until_seq`.
  This repeats on every request until a compatible checkpoint persists.
- The first turn that triggers compaction runs a full-rebuild summarization
  synchronously in the request path. An incompatible checkpoint fails the
  reuse branch, and the background cold-start branch requires that no
  checkpoint exists at all, so the request falls through to the blocking
  summarizer instead of returning a stale summary and refreshing off the
  critical path. Expect added request latency and summarizer LLM spend
  proportional to conversation length, not the usual incremental delta.

The rebuild is chunked to the summarizer prompt budget; each chunk is one
summarizer call bounded by `HISTORY_SUMMARY_TIMEOUT_SECONDS` (default `30`).
A chunk that times out fails the whole summarization: the request fails with
the timeout, no checkpoint is written, and the next request that crosses the
compaction threshold retries the rebuild. Raise the timeout only
if the wave shows repeated timeouts on long conversations; the retry is
otherwise self-correcting. Once one compatible checkpoint persists, that
conversation returns to the incremental summary and windowed-parts paths.

**Handoff-summary checkpoints (one compaction check).** Any stored
checkpoint, whatever model, prompt version or retention policy wrote it, now
windows history and is sent as written, so the invalidation wave above no
longer applies. A checkpoint from an older prompt version (free-prose summary,
five-message tail) is extended incrementally only when model, prompt and
policy all match; otherwise the next compaction rewrites it once, folding the
stored summary in as the previous handoff. Expect one handoff-summary call per
already-compacted conversation, on the first request that crosses the
compaction threshold after the deploy.

**Prompt-cache invalidation wave (user-message send-time stamps).** Every
user-role message now renders with a leading `<sent_at/>` anchor, so the first
request of every conversation after the deploy sends new bytes from its first
user turn onward and can read nothing from the pre-deploy prompt cache. Both
history-snapshot schema versions are bumped (`7` to `8` root, `5` to `6`
sub-agent scoped) so unstamped snapshots are discarded on read rather than
mixed into stamped rebuilds. The cost is one full prompt-cache write per
conversation on its next turn; it is per conversation, self-resolving after
that turn, and needs no operator action. Expect a one-time spike in
`cache_creation_input_tokens` with a matching dip in `cache_read_input_tokens`.

**What to watch.** During the first hours after promotion, expect and confirm
that these subside:

- Summarizer call volume and latency. A spike in calls to the summarizer model
  and in chat request latency is the expected shape of the wave. It must decay
  as conversations re-checkpoint; a flat, non-decaying rate means checkpoints
  are not persisting, not that the wave is still draining.
- `HistoryBudgetExceeded` events. Unlike a summarizer timeout, this is a
  terminal sizing error and is not degraded to a tail-only turn — it surfaces
  to the user. A rebuild prices the whole conversation through the summarizer
  prompt budget, so any increase belongs to conversations that cannot be
  summarized at the configured window, and those need a sizing decision rather
  than a retry.

### Protected Deployment Files

The deploy workflow and repo-local GitHub scripts are intentionally protected:

- `.github/workflows/deploy.y*ml`
- `.github/workflows/publish-image.yml`
- `.github/scripts/**/*`

The active GitHub push ruleset `block-deploy-workflow-file-changes` rejects
pushes that modify those paths. CI also includes a PR guard for the same paths
so attempted changes fail with a clear message.

## Environment Matrix

| Variable | Required | Scope | Notes |
|---|---:|---|---|
| `WORKER_MODE` | Non-local | API, workers | `web`, `worker`, or `both`. Omission defaults to `both` only in local/dev/test environments; all other environments fail startup. |
| `AURORA_ENDPOINT`, `AURORA_USERNAME`, `AURORA_PASSWORD` | Production | API, migrations | Preferred tenant database connection settings. |
| `DATABASE_URL` | Local/fallback | API, migrations | Fallback DSN when `AURORA_*` is not set. |
| `AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED` | Optional, defaults to `true` | API, workers | Set to `false` only after release and provisioning own catalog convergence for every tenant. Startup and lazy agent/tool loads then read persisted catalog data. Use the existing provisioning or explicit catalog sync path before accepting traffic. Keep older catalog-writing tasks out of service during the ownership cutover. |
| `AGENTFLOW_RETIRED_DATABASE_NAMES` | Optional, defaults to `agentflow_control` | API, workers, migrations | Database names excluded from tenant discovery. A legacy `AGENTFLOW_CONTROL_DATABASE_URL`, when set, adds its database name to this list and is otherwise unused. |
| `REDIS_URL` | Yes | API, workers | Shared Redis for budget admission, rate limits, and cancellation. Production-like replicas report unready when a Redis ping fails or exceeds one second. LLM requests are refused with `503` while it is unset or unreachable. |
| `ENCRYPTION_KEY` | Yes | API, workers | 64 hex characters (`openssl rand -hex 32`). Encrypts tenant secrets: provider keys saved through the API, external API keys, MCP OAuth tokens, Slack credentials, toolkit secrets, and run-completion callback signing secrets (a chat request with `callback_url` is refused with `503` without it). |
| `DB_HEALTHCHECK_DATABASE` | Optional | API | Database used by `/ready` before a tenant is bound. Defaults to `postgres`. Workers exclude the configured readiness database from business workloads. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional | API, workers | Per-tenant SQLAlchemy pool budget per process. Worst-case slots are roughly `replicas * warm tenants * DB_POOL_SIZE` held while idle, plus `replicas * bursting tenants * DB_MAX_OVERFLOW` borrowed during bursts (overflow connections close on return), plus one readiness slot per process. Defaults: `1` and `10`. Size against ~80% of the server's `max_connections`; past that, add pgbouncer rather than lowering tenant capacity. Pool env vars are strict: malformed values fail startup instead of silently falling back. |
| `USAGE_METRICS_DEADLINE_SECONDS` | Optional | API | Opt-in deadline for `GET /api/v1/admin/usage/metrics`, including principal-name enrichment. The report runs 28 aggregate queries on at most 4 sessions: 2 queries per session (14 pool checkouts), or 1 query per session (28 checkouts) when `DB_TENANT_REGISTRY_ENABLED=true`. A nonempty user rollup adds at most one batched profile query and checkout. Unset, empty, or `0` (default) means no deadline: a slow or overlapping report returns `200`. A positive number of seconds covers all reporting-gate waits, pool waits, aggregate queries, and profile enrichment in one budget; a report still unfinished then is cancelled and returns `504` with `Retry-After: 30`. Negative or non-numeric values fail startup. The same deadline applies to `GET /api/v1/admin/usage/latency-stages`. |
| `USAGE_METRICS_SHARED_GATE` | Optional | API | Opt-in connection bound for `GET /api/v1/admin/usage/metrics`. `false` (default): R overlapping reports use up to 4R pool connections. `true`: aggregate and principal-profile reads for overlapping reports in one tenant database share the same 4-session gate; combine this setting with `USAGE_METRICS_DEADLINE_SECONDS` to bound queue waits. Admission-leased tenant databases always share this gate. `GET /api/v1/admin/usage/latency-stages` uses the same gate. |
| `DB_POOL_PRE_PING`, `DB_POOL_USE_LIFO` | Optional | API, workers | QueuePool hygiene switches for stale sockets and idle-slot reuse. Both default to `true`. |
| `SSE_HEARTBEAT_INTERVAL_SECONDS` | Optional | API | Finite positive seconds of producer silence before a heartbeat; default `15`. Invalid/nonfinite values refuse startup. |
| `SSE_CONNECTION_SLOT_TTL_SECONDS` | Optional | API | Positive integer distributed slot TTL, default `2100` (30-minute connection lifetime plus five-minute margin). Choose a TTL covering the maximum connection lifetime; zero is invalid because Redis would delete an active slot immediately. |
| `MAX_SSE_CONNECTIONS_PER_REPLICA`, `MAX_SSE_CONNECTIONS_FLEET`, `MAX_SSE_CONNECTIONS_PER_TENANT`, `MAX_SSE_CONNECTIONS_PER_USER` | Optional | API | `MAX_SSE_CONNECTIONS_PER_REPLICA` (default 200) caps concurrent SSE streams in one API process with a local semaphore. `MAX_SSE_CONNECTIONS_FLEET` (default 200) caps them across every replica through the Redis sorted set `agentflow:sse:active_connections`; `MAX_SSE_CONNECTIONS_PER_TENANT` (default 50) and `MAX_SSE_CONNECTIONS_PER_USER` (default 10) are also fleet-wide Redis caps. A stream needs a slot at every level, and a full level returns 503 with `Retry-After: 1`. Zero refuses every new stream. Without reachable Redis, production-like environments refuse new streams (fail closed) and local environments apply only the per-replica cap. `MAX_SSE_CONNECTIONS` is a deprecated alias that sets both the per-replica and the fleet cap; it is honoured for one release and logs a startup warning. |
| `MAX_TENANT_DATABASE_INSTANCES` | Optional | API, workers | Positive per-process tenant engine-cache bound, default `200`. The validated registry configuration rejects zero before startup; it is not a database connection budget. Idle eviction and bounded admission retain their existing behavior. |
| `DB_TENANT_REGISTRY_ENABLED` | Optional | API, workers | Enables managed session leases, per-tenant/process admission, pool lifecycle metrics, and typed fast saturation. Defaults to `true`; explicit `false` remains a reviewed rollback override. |
| `DB_TENANT_ADMISSION_LIMIT`, `DB_PROCESS_ADMISSION_LIMIT` | With managed registry | API, workers | Maximum concurrent managed session leases for one tenant and the whole process. The implicit tenant limit is `min(DB_POOL_SIZE + DB_MAX_OVERFLOW, DB_PROCESS_ADMISSION_LIMIT)` (default `11`); the process default is `50`. Explicit tenant overrides remain authoritative. The tenant value must not exceed `DB_POOL_SIZE + DB_MAX_OVERFLOW` (validated when the managed registry is constructed with `DB_TENANT_REGISTRY_ENABLED=true`; violating configs fail loudly. With the registry off the check is skipped, so a stale limit never blocks the `DB_TENANT_REGISTRY_ENABLED=false` rollback). Size it from measured foreground, child/tool, trace, and worker concurrency; the default is not a connections-per-turn guarantee. Trace-phase writes queue by event loop, tenant and conversation before taking a lease, while PostgreSQL keeps cross-process ordering. Tenant admission precedes process admission so one tenant’s queued borrowers do not occupy global permits. Background work that retries admission (evaluation runs) may hold at most two thirds of the tenant limit, rounded down and at least one (7 of 11), so the rest stays free for interactive requests. Set the process value from the database connection budget described below. |
| `DB_ADMISSION_TIMEOUT_SECONDS`, `DB_BUSY_RETRY_AFTER_SECONDS` | With managed registry | API, workers | Admission wait before `DatabaseBusyError`; HTTP requests receive `503 database_busy` and `Retry-After`. Defaults: `1.0` and `1` second. Admission time must be finite and at least `0.001` seconds; retry-after must be a positive integer. |
| `DB_TENANT_IDLE_EVICTION_ENABLED`, `DB_TENANT_IDLE_TTL_SECONDS`, `DB_TENANT_SWEEP_INTERVAL_SECONDS` | Optional | API, workers | Idle engine eviction defaults to enabled. Defaults: `true`, `900`, and `60` seconds. Only engines with zero managed leases and zero checked-out connections are removed; disposal happens outside the registry lock. TTL and sweep interval must be finite and at least `0.001` seconds. |
| `DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS` | With managed registry | API, workers | Bounded drain for active session leases and in-progress engine initialization before engine disposal. Default: `20` seconds; finite and nonnegative, including explicit `0` for immediate shutdown. |
| `AGENTFLOW_ALLOW_NO_DATABASE` | No | API, scripts | Set `true` only for health/docs-only mode. |
| `OPENAI_API_KEY` | Usually | API | Required for OpenAI-backed LLM calls unless tenant BYOK supplies a key. |
| `OPENROUTER_API_KEY` | Optional | API | Platform default OpenRouter key; tenants may still store BYO OpenRouter keys. |
| `OPENROUTER_API_BASE` | Optional | API | OpenRouter-compatible base URL override. Defaults to LiteLLM/OpenRouter defaults when unset. |
| `OR_SITE_URL`, `OR_APP_NAME` | Optional | API | Sent as OpenRouter attribution headers for platform/local requests when configured. |
| `REDIS_URL` | Budget enforcement | API | Required for monthly budget reservations and shared rate limits. LLM budgets are always enforced: the API does not start without the budget Redis authority, and every provider call is refused before dispatch once a workspace, account, user or run budget is reached (agent chat runs fail with `error_category` `tenant_budget` / `user_budget`; direct LLM endpoints return `429` `budget_limit_reached` / `user_budget_limit_reached`). Caps are managed through `/admin/budget`; also enables shared cache behavior. Compose default is `redis://redis:6379`. |
| `TENANT` | Local/single tenant | API, scripts | Default tenant for local dev and single-tenant jobs. |
| `TENANT_NAMES` | Multi-tenant | workers, migrations | Comma or whitespace separated tenant DB names. |
| `PREWARM_TENANTS` | Recommended | API | Comma or whitespace separated tenants to bootstrap at startup. |
| `TENANT_DATABASES_EXCLUDE` | Optional | workers, migrations | Comma or whitespace separated non-tenant database names to skip during PostgreSQL discovery. |
| `BATCH_WORKER_MAX_BACKGROUND_TASKS` | Optional | workers | Process-wide maximum for long-lived asynchronously dispatched batch operations across all tenant workers. Defaults to `20`. PostgreSQL claims remain authoritative; local capacity only defers admission. |
| `BATCH_WORKER_MAX_BACKGROUND_TASKS_PER_TENANT` | Optional | workers | Per-process limit for one tenant across all job operations. Defaults to the process limit. A quota-bound tenant leaves free slots available to other tenants. |
| `DEV_AUTH_BYPASS` | Local only | API | Must never be true in production. |
| `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` | Production | API | JSON array of trusted user-token issuers (`issuer`, `audiences`, `provider`, optional `jwks_url`/`discovery`, `algorithms`, `tenant_claim`); see [authentication](authentication.md). Load-bearing for `/api/v1` routes unless a static signing key or an admin authentication provider is configured. Replaces the deprecated `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES`. |
| `AGENTFLOW_AUTH_STATIC_ISSUER`, `AGENTFLOW_AUTH_STATIC_AUDIENCES`, `AGENTFLOW_AUTH_STATIC_ALGORITHM`, and `AGENTFLOW_AUTH_STATIC_SECRET` or `AGENTFLOW_AUTH_STATIC_PUBLIC_KEY` | Optional | API | Verify user tokens your backend signs with a fixed key; satisfies the production user-auth requirement. Prefer the public key: anyone holding the secret can mint tokens for any tenant. `AGENTFLOW_AUTH_STATIC_PROVIDER` labels principal IDs (`jwt` by default) and the `_PREVIOUS_` key variables support rotation; see [static signing keys](authentication.md#static-signing-keys). |
| `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` | Production | API | The same entries plus `machine_when`, for machine-to-machine tokens. Load-bearing for internal service calls while `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` is true. Leave it unset with a [machine authentication provider](admin-auth-providers.md#machine-authentication-providers). Replaces the deprecated `AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES`. |
| `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE` | M2M | API | Required scope on machine tokens. Replaces the deprecated `AUTH0_M2M_REQUIRED_SCOPE`. |
| `AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE` | M2M delegation | API | Additional scope required when a verified machine token carries signed namespaced `actor_user_id`, `actor_issuer`, and `actor_provider` claims. Defaults to `agentflow:delegate`. Replaces the deprecated `AUTH0_M2M_DELEGATION_REQUIRED_SCOPE`. |
| `AGENTFLOW_AUTH_TENANT_CLAIM`, `AGENTFLOW_AUTH_DEFAULT_TENANT` | Optional | API | Claim path of the tenant in user and machine tokens, and the tenant for tokens without one (a different token tenant is refused). |
| `AGENTFLOW_AUTH_CLAIM_NAMESPACE`, `AGENTFLOW_AUTH_CLAIM_KEY`, `AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY`, `AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES` | Optional | API | Where AgentFlow's custom claims live in tokens. Replace the deprecated `AUTH0_CLAIM_*` and `AUTH0_LEGACY_CLAIM_*`. |
| `AUTH_SERVICE_ISSUER`, `AUTH_SERVICE_AUDIENCE`, `AUTH_SERVICE_JWKS_URL` | Deprecated | API | AgentFlow Auth broker JWT verifier. Matching issuers are verified against the broker JWKS; other issuers use the trusted issuer lists. |
| `DD_TRACE_ENABLED`, `DD_LLMOBS_ENABLED`, `DD_LLMOBS_ML_APP` | Optional | API | Use lowercase `DD_LLMOBS_ML_APP`. |
| `AGENTFLOW_OBSERVABILITY_BACKEND`, `AGENTFLOW_{METRICS,TRACING,LOG_TRACE_CORRELATION,LLM_TRACING}_ENABLED` | Optional | API, worker | Backend choice and per-signal switches; see [observability](observability.md). Datadog needs the `[datadog]` extra. |

### Tenant migration and worker inventory

The provisioner registers each tenant after its requested migrations and bootstrap succeed. PostgreSQL stores the
exact tenant name and verified Core/extension heads in a versioned `[agentflow-catalog:v1]` machine block in
`COMMENT ON DATABASE`. The database owner can write this metadata without superuser privileges or custom-parameter
grants. Any existing human comment is preserved byte-for-byte before the machine block. Comments are visible through
the cluster catalog: the machine block contains only membership, migration heads and provisioning lifecycle metadata,
never credentials, tokens or application records. Cluster-wide discovery and fleet readiness each use one catalog
query. A scratch database, renamed restore, or template clone requires its own registration.

Published `agentflow.tenant`, `agentflow.migration_heads` and `agentflow.provisioning` GUC receipts remain readable.
The first comment write captures a SHA256 fingerprint of the exact sorted recognized legacy setting strings, including
the absent-settings case. That explicit cutover makes the comment authoritative while the legacy settings stay
unchanged. A later legacy writer, malformed JSON, duplicate keys, unknown marker version or conflicting identity fails
closed for operator review. Registration still verifies the actual version tables before publishing metadata; the
comment does not replace the selected tenant's runtime schema check. No historical migration is changed.

On adoption, supply the verified existing database names in `TENANT_NAMES` to the deployment migration job. Each
successful explicit migration registers its database using the database owner's credentials. Verify the returned
roster with `discover_tenants_from_postgres()` before removing the explicit inventory from workers. `TENANT` and
`TENANT_NAMES` continue to select an explicit workload. A missing database fails migration and must be provisioned
through the tenant provisioner. An empty discovered inventory fails the deployment migration job. Withdrawing a
database while retaining its data requires removing its machine membership and any legacy enrollment, as well as its
explicit inventory entry. Preserve the human comment; do not hand-edit the machine JSON or use an old GUC writer after
cutover. A schema-advancing failed rollout must retain its maintenance hold and use the reviewed forward-recovery path.

Pre-migration workload and artifact-catalog SQL audits use an operator-owned, read-only connection to the selected
tenant database. They do not provision, bootstrap, register, or admit runtime work. Each tenant is inspected
sequentially with one non-pooled connection, bounded statements, and guaranteed disposal. Ordinary runtime access
still requires the current migration lineage. Optional workload-audit provider/native authentication probes remain
runtime checks for a migrated database; the pre-migration deployment audit does not request those probes.
Operator connections honor `DB_PGBOUNCER_MODE` using the existing driver and dialect cache settings. Timeouts are
transaction-local; they do not require additional PgBouncer startup-parameter tracking.

### Retrying partial tenant provisioning

Provisioning creates the tenant database before S3 effects and records a versioned `agentflow.provisioning`
database setting before each external stage. A failed stage leaves that receipt intact. Retry the same ordinary
provision command after repairing the failed dependency:

```bash
uv run python -m agentflow_core.database.tenant_provisioning acme
```

Use the original `--no-s3`, `--no-seed`, or `--no-migrations` options only when that partial setup is intentional.
The returned `database_created` / `s3_bucket_created` fields describe the current attempt, not historical ownership.
Retries rerun idempotent migration, storage configuration and bootstrap stages against current code. The initial
model defaults and clearing their pending intent commit together; later retries preserve saved model choices.
There is no automatic rollback or deletion of existing resources. S3-first teardown is unchanged.
High-level provision/deprovision rejects infrastructure names before any connection or storage side effect:
PostgreSQL system databases, the provisioner's captured admin database, the configured readiness database,
retired control databases and declared non-tenant exclusions. The existing signed-principal/tenant-bound route
policy is unchanged. Low-level database creation remains available for explicit installation maintenance.

The database owner can inspect the last attempted phase from an admin connection, even before tenant migrations:

```sql
SELECT d.datname, item
FROM pg_catalog.pg_database d
JOIN pg_catalog.pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
CROSS JOIN LATERAL unnest(s.setconfig) AS item
WHERE d.datname = 'acme' AND item LIKE 'agentflow.%'
ORDER BY item;
```

`GET /api/v1/tenants/acme/provisioning-status` distinguishes existence from readiness. Readiness requires the exact
tenant membership marker, compatible current migration-head receipts, and a completed provisioning receipt with
no pending model initialization when a provisioning receipt exists. Previously adopted databases without this new
receipt remain supported. Concurrent cooperative provisioners fail fast using a tenant-specific session advisory
lock on one explicit maintenance connection; it does not occupy managed business admission. Drain legacy
provisioning writers during rollout because older code does not acquire this lock. This receipt does not add a
new business-request traffic gate or unregister existing tenants during reprovisioning.

PostgreSQL cannot atomically commit `CREATE DATABASE` with its first database setting. If a process stops in that
small interval, the database exists without a provisioning receipt. Retry treats it as pre-existing and preserves
its model selections; an operator must verify creation history and intended defaults explicitly. Never infer fresh
ownership from an empty schema, erase data, or mark a pending receipt complete manually. Normal restore procedures
must include database-level settings along with tenant data; verify restored membership and migration receipts
before adoption. No separate admin-database schema or automatic installation migration is introduced.

### Native document parser limits

The normal Core Office/PDF/image paths run native work in fresh child processes: DOCX, XLS/XLSX full and preview
reads, PPTX native text and package preparation, LibreOffice conversion, slide PDF/OCR/archive creation, PDF native
text and image-policy preflight/rendering, selected PDF page count/text/cropped views, image inspection and encoding,
image normalization, and PDF detail-image views. Existing public synchronous helpers remain available for standalone
callers; Core runtime paths use the bounded async entrypoints. Text, JSON, HTML and CSV attachment extraction and
uploaded KB HTML use the same worker boundary. Website fetches remain in the host; one worker extracts the fetched
page's content, metadata and crawl links, retaining the existing host URL/redirect/robots policy without refetching.
Attachment HTML's preview and complete KB/web HTML intentionally retain their distinct formatting contracts.
Built-in JSON/HTML-aware chunking also runs its structural parser and splitting in the same child boundary;
parsed chunk contents, IDs, positions, counts and metadata return through the data-only transport. File ingestion's
newline normalization and raw async HTML callers' original coordinates remain distinct. Metadata attachment and
neighbor/provenance assembly remain in the host; semantic/provider work is unchanged. Built-in async structural
parser timeouts and worker failures become typed chunking failures rather than abandoned host threads.
Standalone synchronous helpers retain their signatures, and custom chunker implementations retain their existing
execution contract. Installed extension call sites require their own inventory and migration.

The child receives local paths and data-only JSON, inherits no provider credentials or dotenv configuration, and
installs limits before importing native parsers. Dates, tuple spans and byte images survive the transport without
pickle. Fixed-token sizing resolves only the host's existing tokenizer asset-cache path (`TIKTOKEN_CACHE_DIR`,
then `DATA_GYM_CACHE_DIR`, then the host temporary directory's `data-gym-cache`) into the worker environment.
Explicit empty cache selection retains the SDK's no-cache behavior. Provider credentials and unrelated SDK
settings stay stripped. Offline installations still need the existing fixed tokenizer asset provisioned; this
change neither downloads nor embeds a new encoding. Provider credential resolution, budget admission,
transcription requests and cache receipts remain in the host. PDF captures have validated ranges and checksums; transcription uses the exact preflight pixels, not a rerender.

`DOCUMENT_PARSER_CPU_SECONDS=60` bounds each process's CPU; `DOCUMENT_PARSER_WALL_SECONDS=120` bounds an admitted
operation's elapsed work and retains the existing converter deadline. Image inspection retains its 10-second wait,
and detail-image preparation its 60-second wait. `DOCUMENT_PARSER_MEMORY_MB=1024` sets a Linux address-space ceiling;
macOS has CPU/wall enforcement without claiming Linux address-space isolation. External converter/OCR children
inherit the resource limits and process group. Timeout or cancellation kills the group and reaps the worker before
releasing capacity and removing inputs/outputs. JSON messages/results have a 64 MiB budget; binary slide/package
outputs retain their existing 128 MiB contract through checksum-verified temporary files, rather than JSON base64.
Cached slide ZIP decompression and source/slide checks run in the same worker. Its decoded transfer permits exactly
40 additional framing bytes (manifest length and original archive checksum), while the combined manifest/PDF still
has the existing 128 MiB limit. The host consumes the bounded, checksum-verified manifest and raw PDF; source and
rendered checksums, physical slide numbers, Unicode OCR text and public standalone decoder signatures are retained.
File-source ZIP expansion also runs in that worker, preserving its existing 1,000-member, 100 MiB/member,
500 MiB/expansion and compression-ratio checks. The extraction directory is allocated only after native admission;
successful files retain a directory owner for the source's lifetime, while failure/cancellation removes the current
partial directory after the worker has stopped. The public synchronous ZIP utility remains available for standalone
callers, and member identities still use the original archive path plus the exact member path.

`DOCUMENT_PARSER_CONCURRENCY=2` limits active native operations per event loop. Admission occurs before serialization
and temporary staging, so queued operations do not allocate extra files or descriptors. Parser/pipeline capacities
and single-flight gates respect event-loop lifetime. Size the limits with total API/worker counts and converter/OCR
children; they are not a fleet-wide memory reservation. CPU limits include cold imports. A costly file can now fail
within declared resource bounds: tune limits within their startup-validated ranges or split the source. Failures
never publish partial extraction as complete evidence or new slide assets. Rolling back code needs no data migration.

Public sync utility calls, installed extension usage, and other unlisted extractors require separate
migration/qualification; this worker does
not establish a general filesystem or network sandbox. No production parser configuration was changed by the local
verification.

### Batch background capacity

`BATCH_WORKER_MAX_BACKGROUND_TASKS` retains its existing default of `20`, but the limit is process-wide across all
tenant `BatchJobWorker` instances. It covers long-lived operations dispatched into asyncio tasks, including async
tool/sub-agent, knowledge-base lifecycle, and artifact-goal work. Provider submitted-job polling is independent and
unchanged. PostgreSQL claims remain the durable ownership fence; the in-process lease only decides whether local
execution may start now.

This is deliberately a per-process backpressure setting, not a fleet-wide semaphore. With dedicated workers, the
configured upper bound for long-lived work is approximately `worker replicas × BATCH_WORKER_MAX_BACKGROUND_TASKS`.
Keep `WORKER_MODE=web` on API replicas and run background polling only in explicitly sized `WORKER_MODE=worker`
replicas. Paid provider calls remain governed by the durable claim and budget-admission paths; do not treat this
setting as the billing or duplicate-execution authority.

Tenant workers alternate between interactive-first and oldest-first polling after a successful dispatch. User-requested goal checks, conversation wakes and messaging turns can pass queued bulk work. The next oldest-first poll preserves progress for older jobs. PostgreSQL ownership claims still fence duplicate dispatch across workers.

Capacity admission is non-blocking. A job that cannot start remains queued in PostgreSQL and is reconsidered by the
normal poll loop. Under contention, tenant names receive FIFO turns, so a tenant can start one job before rejoining
behind other waiting tenants. Rollback requires no data migration: restore the earlier worker image and review the
setting because that image interprets the same variable as a per-tenant limit.

DogStatsD reports `worker.batch.background.capacity`, `active`, `waiting_tenants`, `deferred`, `admitted`, `wait_ms`,
`lease_hold_ms`, and `active_by_tenant`, plus `worker.batch.oldest_queue_age_ms`,
`worker.batch.stale_jobs_recovered`, and `batch.job.claim_not_acquired`. Tenant and operation tags are bounded domain
dimensions; job IDs are never used as metric tags.

### Managed tenant database capacity rollout

The managed registry and idle eviction are enabled by default. Tenant pools retain one idle connection
(`DB_POOL_SIZE=1`); the existing burst allowance remains `DB_MAX_OVERFLOW=10`, so the physical per-tenant
checkout maximum is **11**. Implicit managed tenant admission is the smaller of configured physical pool capacity
and the process limit (**11** per tenant and **50** per process under standard defaults).
Explicit environment overrides remain authoritative and are validated against actual pool capacity.
The admission wait remains one second across tenant then process gates; it is not extended to hide saturation.
Real foreground and three-child background scenarios require the supported burst capacity: the fixed
five-permit profile saturated concurrent system-event sequence reservation, while physical-capacity admission
plus trace-write queuing and tenant-first fairness passed all four scenarios. Raising capacity alone did not
resolve the trace-writer contention. Lease diagnostics also observed worker recovery, child reply polling,
history reads and root-turn acquisition alongside trace writes.
Fleet worker polling still touches discovered tenants, so TTL eviction does not make periodically polled engines idle;
capacity LRU eviction remains the bound when such a fleet exceeds the registry cache. Worker distribution is unchanged.

Eviction starts on the first tenant engine creation, sweeps every 60 seconds and closes engines idle for
900 seconds only when they have no pending/active managed leases or physical checkouts. Capacity pressure can
also evict an unused least-recently-used engine. Request handlers and workers obtain databases from the same
registry; its installed session factory wraps both `get_async_session()` and existing `db.async_session_factory()`
callers. Workers retain `tenant_context` per tick. PGVector borrows that managed factory rather than creating a
separate per-KB pool. Readiness owns one separately budgeted slot.

Budget the PostgreSQL worst case as `replicas * worst case per process`, plus migration and admin reserve. Each
process logs its own worst case at startup (`database.connection_footprint`, with its `WORKER_MODE`) and warns when the
registry is off. Set `DB_MAX_CONNECTIONS_PER_PROCESS` to make startup fail when the configured worst case exceeds it.
Under the default settings:

<!-- connection-budget:start (generated by agentflow_core/database/connection_budget.py) -->
| Registry | Tenant engines | `DB_POOL_SIZE` | `DB_MAX_OVERFLOW` | `DB_PROCESS_ADMISSION_LIMIT` | Held idle | Checked out | Readiness | Worst case per process |
|---|---|---|---|---|---|---|---|---|
| on | 200 | 1 | 10 | 50 | 200 | 50 | 1 | **251** |
| off | 200 | 1 | 10 | not enforced | 200 | 2200 | 1 | **2201** |
<!-- connection-budget:end -->

The table is generated by `agentflow_core/database/connection_budget.py`, the same function the startup log uses;
`tests/unit/framework/test_connection_budget.py` fails when it drifts (regenerate with
`python -m agentflow_core.database.connection_budget`). Default managed admission limits leases; it does not replace the idle/physical
connection budget. Observe `database.admission.*`, `database.pool.*`, `database.registry.*`, and
`database.session.lease_hold_seconds` across request and worker processes. A connection proxy and NullPool
remain future infrastructure work and are not configured by this change.

### Runtime tenant cache identity

Tool, agent and KB runtime caches use the same validated tenant identity as
`get_database()`; there is no shared `_default` cache namespace. A bound task
tenant takes precedence over configured standalone `TENANT`, then the database
name in `DATABASE_URL`. Explicit standalone configuration remains supported.
Cache invalidation from a later bound task reaches entries created through that
same standalone configuration. With no resolvable tenant, these caches fail
before loading state; KB registration and replacement fail before initialization.

Authenticated HTTP and MCP entrypoints bind the signed principal's tenant through
the auth middleware/context adapters. Worker polling and startup prewarming use
`tenant_context`, which restores the preceding binding when the operation exits.
Standalone utilities such as `agentflow_core/scripts/inspect_agent.py` may use the configured
database identity without an HTTP principal.

Multi-tenant API and worker installations must explicitly select `context` after qualifying
all entry points. See [tenant, secret and recovery qualification](operations/tenant-secrets-recovery.md)
for the qualification commands and the maintenance-only MCP/LLM secret migration.

`AGENTFLOW_TENANT_ROUTING_MODE` explicitly selects this boundary. The default
`configured` preserves standalone `TENANT`/database-name selection. In `context`
mode, every database/cache access requires the DB task ContextVar: an unbound
task fails before I/O even when `TENANT` and `DATABASE_URL` are configured.
Authenticated entrypoints must bind the resolved principal's tenant, and workers
must enter `tenant_context` before their first business read. A forgotten binding
cannot select a configured tenant in this mode. The existing signed/tool-tenant
consistency checks apply in both modes.

Credential caches apply that boundary before returning a warm value: tenant
external API keys, tenant LLM keys, and resolved provider credential read/write
entries all check the active database, execution and signed principal identities.
In configured mode an unbound trusted standalone caller may supply an explicit
tenant; context mode requires its task binding even on a cache hit. Tenant service
tier and web-search settings apply the same identity check. User budget configuration reads use the tenant database directly.
The check adds no database or network round trip and does not change credential
TTL, rotation, budget caps or provider fallback policy.

Conversation title tasks and MCP OAuth refresh locks use the canonical tenant
namespace rather than an empty placeholder. A title task retains its selected
tenant through generation and writes. Idle process-local refresh locks do not
retain closed event loops; active same-tenant refresh calls still share a lock.

Dynamic prompt-block cache keys also resolve the database tenant before a warm
lookup, including standalone workers without a tool context. Conflicting bound
identities fail before cache access. If no tenant resolves, tenant-agnostic blocks
can still render, but their output is not cached under a shared placeholder.

Qualify authenticated requests, polling/batch-resume workers and extension-owned
background entrypoints before selecting `context` for a server installation.
A standalone utility that intentionally relies on its configured DSN may select
`AGENTFLOW_TENANT_ROUTING_MODE=configured` for that invocation; utilities that
bind `tenant_context` also work in context-only mode. Explicit operator/provisioner
connections retain their existing separate authority. No installed routing mode,
fleet inventory or tenant-discovery policy is changed or inferred here.

Saturation is intentionally handled before SQLAlchemy checkout: admission waits only
`DB_ADMISSION_TIMEOUT_SECONDS`, then the API returns a retryable `503` instead of inheriting the 30-second
`DB_POOL_TIMEOUT`. Do not set the admission limits above physical pool capacity; doing so reintroduces QueuePool waits.
This managed registry is the runtime control for concurrent-evaluation `QueuePool limit ... connection timed out` failures.
Explicit `DB_TENANT_REGISTRY_ENABLED=false` or `DB_TENANT_IDLE_EVICTION_ENABLED=false` overrides disable those protections.
Rollback is either `DB_TENANT_REGISTRY_ENABLED=false` plus an ordinary service restart, or an ordinary image rollback.
Neither path needs a migration. This change does not authorize increasing pool sizes; connection-budget changes remain
a separate capacity decision.

### Memory embedding-provenance rollout

Revision `0242_memory_embedding_provenance` deliberately leaves historical
vectors unlabelled. The migration only adds a nullable column: it does not
build an index, call an embedding provider, or rewrite existing rows. This
makes the schema compatible with a rolling old/new application deployment.

After the new image is deployed, every new or changed archival memory stores
its vector and exact model together. Historical rows with missing or mismatched
provenance remain available to keyword recall, but semantic recall, candidate
selection, and vector dedup exclude them until they are re-embedded. That
temporary quality reduction is intentional: unknown vectors are never treated
as if they belonged to the current model space.

Re-embedding is automatic. Tenant bootstrap queues a `memory_reembed` batch job
whenever any archival row lacks a vector from the tenant's current memory
embedding model, and changing the tenant's embedding model queues one in the
same transaction. The batch worker embeds the rows one 32-row provider request
at a time, writes a vector only when the row still holds the content that was
embedded, and fails the job (visible in `batch_jobs`, event
`memory_reembed.failed`) if any row still lacks a current vector at the end.
The job is idempotent: a lost lease requeues it, and a queued job absorbs
further triggers.

Do not infer a historical model from vector width: different models can share
the same dimension. Do not stamp a model name onto an old vector unless the
original model is independently proven. Re-embedding is what makes the vector
and its provenance trustworthy.

Until a tenant's re-embed completes, a new archival memory that restates a
legacy fact is stored as a separate row, because legacy rows are excluded from
vector dedup. Re-embedding never merges rows, so those duplicates persist;
keeping the window short is the mitigation.

Rollback requires no data rewrite. The older image ignores the nullable
provenance column, and the newer image queues the same idempotent re-embed job
again at bootstrap. Schema downgrade drops the column but is not required for
an ordinary image rollback.

### Embedding storage width

`EMBEDDING_STORAGE_DIMENSION` (`agentflow_core/llm/embedding_dimensions.py`, 1536) is the width of every stored vector:
`kb_documents.embedding`, its `title_`/`description_`/`context_embedding` field columns and
`memories.content_embedding`. It is one constant for the whole deployment, not a per-tenant or per-KB setting. A model
that accepts a `dimensions` parameter is asked for exactly this width; a narrower model is zero-extended to it (cosine
distance is unchanged); a wider model cannot be used. Every vector column carries an HNSW index, and pgvector's HNSW
indexes `vector` columns of at most 2000 dimensions, so the width cannot exceed 2000 while the indexes exist.

Changing it is a schema migration, not a configuration change. Ship a revision that drops the HNSW indexes, alters each
vector column to `vector(<new width>)` (existing vectors of the old width must first be cleared or re-embedded, since a
cast between widths fails), changes the constant in the same release, recreates the indexes with
`online_index_v1.create_index_concurrently`, and then rebuilds every knowledge base and re-embeds archival memories.

Each chunk row records the model its vectors came from (`kb_documents.embedding_model`) and the processing fingerprint
of the build that wrote it (`kb_documents.kb_cache_fingerprint`). Revisions `0488`–`0490` add the columns, fill existing
rows in committed batches of 1,000 (model from `knowledge_bases.config`, fingerprint from the chunk metadata) and index
`(kb_id, kb_cache_fingerprint)` concurrently. All three are backward compatible. The fill takes time proportional to
`kb_documents`; a rerun after an interruption continues where the committed batches stopped.

### Personal Wiki partition-schema rollout

Revision `0243_personal_wiki_scope_partition` changes the `wiki_pages`
primary key from `(owner_user_id, path)` to
`(owner_user_id, scope_partition_key, path)`. It does not backfill rows or
recompute content. PostgreSQL supplies the constant quarantine value when the
column is added, builds the replacement unique index concurrently, and then
takes a short exclusive lock only to swap the primary-key constraint. Schedule
the migration away from unusually long Wiki transactions and monitor lock
waits, but a full Wiki maintenance window is not required.

The migration preserves every existing page under the explicit
`wiki:unpartitioned:v1` key. That is a quarantine namespace, not an inferred
account assignment. A scoped runtime never falls back to it, and no operator
should copy those rows into an account or location without separately proving
the owner and destination scope. Record this post-migration inventory once per
tenant:

```sql
SELECT scope_partition_key, count(*) AS page_count
FROM wiki_pages
GROUP BY scope_partition_key
ORDER BY scope_partition_key;
```

For this storage-only rollout, every row must still be
`wiki:unpartitioned:v1`. No runtime configuration can activate Personal Wiki
partitioning in this revision; the service remains pinned to the quarantine
namespace even when the broader runtime-session partition flag is enabled for
completed resources. A later Wiki promotion must supply its own completed
isolation matrix and legacy-owner disposition before scoped writes begin. Its
hard prerequisites include partition-aware sleep-time curation, prompt-cache
keys and invalidation, tools, UI scope switches, workers, maintenance paths,
and rollback evidence.

The migration retains the quarantine default, so pre-`0243` and `0243` writers
can overlap during this storage-only rollout: an older writer can create only
an unpartitioned quarantined row, and the new image is also pinned to that same
namespace. An image-only rollback is therefore safe before Wiki partition
activation. The downgrade refuses when any row is outside the explicit legacy
namespace. After a later release permits scoped Wiki writes, do not resume an
older image or downgrade this schema: roll forward, or restore the complete
pre-activation backup if data corruption requires a full database rollback.

## Auth Modes

Local development can use:

```bash
DEV_AUTH_BYPASS=true
DEV_TENANT_NAME=agentflow
```

Production user calls use bearer tokens from an issuer in
`AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS`, or tokens your backend signs with the key
in `AGENTFLOW_AUTH_STATIC_*`. Internal machine-to-machine calls use
tokens from an issuer in `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` plus
`AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE`, and may pass the target tenant/user context
through the existing internal headers. See [authentication](authentication.md).

## Canonical Commands

```bash
uv sync --locked
uv run ruff check . --fix && uv run ruff format .
uv run pytest tests/unit -m "not real_api and not live" --no-cov
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python agentflow_core/scripts/db_migrate.py
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow TENANT=agentflow uv run python agentflow_core/scripts/migrate_tenants.py
make doctor
```


### Measuring pool reuse before changing retention

`agentflow.database.pool.checkout`, `pool.checkin` and `pool.connection_hold_seconds` are emitted by the common
SQLAlchemy engine layer with either `DB_TENANT_REGISTRY_ENABLED` value. Counts include readiness/background pools;
checkouts mean leases, whereas `database.connection.opened` means successful physical socket creation. Managed
admission gauges remain owned by the optional registry. Set `DD_TRACE_ENABLED=true` and a reachable
DogStatsD agent to collect metrics. Enabling the managed registry is not required for checkout/hold observations.

Compare opens and closes with checkouts, plus hold-time tails under representative mixed traffic. Retaining more
slots within the same total capacity avoids overflow close/reopen churn, but increases the idle floor across every
cached tenant engine. Before setting `DB_POOL_SIZE=11, DB_MAX_OVERFLOW=0` in place of the default `1/10`, verify all replicas and
processes, warm/cached tenant counts, background/readiness pools, migration/other clients and actual server
`max_connections` with headroom. A local same-capacity benchmark alone does not justify that fleet setting.
The benchmark's fleet calculation includes one readiness slot per declared process, in addition to tenant
pools; knowledge-base vector reads and writes borrow tenant pool sessions. Account for migrations and other services through `--other-connections`; these cannot be inferred
from an application-only benchmark.

### Tenant provisioning authority

The operator provisions a tenant through `POST /internal/tenants/{tenant}/provision` using a machine token with
`agentflow:tenants:provision` bound to that tenant. Restrict ingress to the internal routes to operator traffic.

`DELETE /internal/tenants/{tenant}` is an operator control-plane operation. Issue a signed machine token
with `agentflow:tenants:deprovision` using the configured trusted machine issuer/audience. Tenant-admin
permission alone does not authorize teardown. The token's tenant must match both the path and the explicit
`confirm_tenant` body field; a token for one tenant cannot remove another tenant. Existing installation-side
`TenantProvisioner` calls remain available to provisioning jobs. Grant this permission only to the installation's
operator client, never to customer admin clients.

Local security conveniences require explicit `LOCAL_DEVELOPMENT=true`; setting `ENVIRONMENT=development`
does not enable them. Invalid settings now prevent startup in every environment.

### Production-safe Docker defaults

`make start` (and the `agentflow` service in `docker-compose.yml`) is the production entrypoint and is safe by default:

- `LOCAL_DEVELOPMENT` defaults to `false` and the generated `.env` sets `DEV_AUTH_BYPASS=false`.
- `make start` refuses an `.env` with `DEV_AUTH_BYPASS=true` unless `LOCAL_DEVELOPMENT=true` is set in the shell or `.env`.
- The API (8000), PostgreSQL and Redis publish on `127.0.0.1` only. Put a reverse proxy or load balancer in front to
  expose the API.

Local development opts in explicitly:

- `make dev` / `make dev-db` run the `agentflow-dev` service, which sets `LOCAL_DEVELOPMENT=true`; a `.env` created by
  `make dev` sets `DEV_AUTH_BYPASS=true`.
- To run the production image locally with the bypass, opt in for that run: `LOCAL_DEVELOPMENT=true make start`.
- `.env.sample` leaves `LOCAL_DEVELOPMENT` commented out. For a host-run server (`uvicorn agentflow_core.main:app`), uncomment it in your
  local `.env`.

### Sandbox authenticated HTTP migration

`integration.client(id)` now delegates to host `integration.request`. The host enforces the tool's persisted
integration dependency, tenant availability, runtime integration policy, saved HTTPS origin and network allowlist.
It injects the saved key only on that destination, refuses redirects, caps request/response bodies at 1 MiB,
uses the existing public-network resolver for the socket, and redacts saved credential echoes without truncating legitimate API data. Customer code receives API data. The Deno process has `--deny-net`; `fetch` delegates to the
host transport. Fetch redirects are refused. Saved tools and credentials are not rewritten.

Before adopting this SDK/runtime, inventory and qualify existing `integration.client` and `fetch` callers through
ordinary owner-approved workflows, including APIs that redirect or transfer bodies above the transport limit.
This is an adoption gate independently of raw-access retirement: leaving the raw flag true preserves that method,
not the previous SDK/fetch transport behavior. Hosted workflow compatibility has not been established here.

Raw `integration.credential(id)` is deprecated. On a guard-aware runtime after migration 0393, only tool IDs
captured in the migration's committed legacy cohort retain compatibility access; newly saved tools are host-only.
The migration fences tool writes while capturing that cohort and never rewrites saved source. Existing tools keep
their behavior until verified tenant retirement. **Existing legacy raw exposure remains open** until operators
complete the following activation sequence; source changes alone do not establish hosted adoption:

1. Inventory every requested consumer tenant's active and archived saved tools/toolkit sources for raw credential
   calls, including direct RPC and generated wrappers. Monitor `sandbox.raw_integration_credentials_used` (tenant/tool
   metadata only). Source grep is only a starting point; review owner-maintained source and ordinary runs. Do not print credentials. Hosted inventory has not been established here.
2. Migrate custom API callers to `integration.client(id)`. Built-in integration callers needing raw credentials
   require reviewed host-managed operations before retirement; do not silently remove supported capabilities.
3. Verify ordinary saved-tool behavior and response/auth contracts in the candidate consumer composition. Confirm
   no supported caller still depends on raw exports.
4. Retire each verified tenant with the explicit capability-cutover command below. Its row-locked transaction
   rechecks the exact inventory/review revision, actual workflow proofs for each serving runtime, and a fresh
   serving-role rollout attestation. Audit failure rolls back retirement. The existing installation-wide
   `SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED=false` remains an additional kill switch; setting it true cannot
   reopen a tenant that has retired. Do not flip a fleet-wide flag before all supported tenants are qualified.
5. Remove the compatibility method and flag only after all consumers have activated retirement. Migration 0393 is
   not backward compatible with a runtime unaware of tenant admission: do not roll retired tenants back to such
   a runtime. Recovery is a reviewed forward fix. This source work does not authorize hosted deployment or activation.

Current repository raw-call consumers include the SDK, scope/credential component tests and authoring references;
those reads do not prove the hosted inventory. Open SugarBun PR #2614 changes the SDK transport and removes Deno.
Before adoption, preserve the host `integration.request`/`http.request` methods, SDK delegation and retirement gate,
changing only the `callHost` adapter. Its network policy must enforce the same public-only socket boundary without
`.internal`/`.local` exceptions. Qualify that composed runtime separately; Deno verification is not SugarBun proof.


Memory and Wiki remain separate stores. Memory retains short personal preferences and facts; Wiki retains
structured durable notes. Their independent curator claims, outcomes and watermarks are preserved. Within one
maintenance run, identical owner/partition/cursor slices share a single transcript load and citation expansion;
different bounds or visibility reload independently. Saving a memory no longer suppresses review of unrelated facts
in the same transcript. Forgetting retains the existing anti-resurrection suppression; targeted forgetting tombstones
would be a separate change because skipping the entire memory slice still omits unrelated facts after a forget.

### Inspect and review a sandbox credential retirement inventory

Run `PYTHONPATH=. uv run --locked python agentflow_core/scripts/sandbox_credential_inventory.py --tenant <tenant>` using that
installation's existing database configuration. Add `--read-module-blobs` to read the exact hash-verified toolkit
archives through its configured tenant storage. Use one explicit `--tenant` per requested tenant; the command never
discovers databases, edits source or converges grants. Default inventory and source-review modes never change
retirement policy; only the explicit retirement action below may write it. PostgreSQL
connections set `default_transaction_read_only=on` and verify the actual database name and read-only transaction.
The query includes custom/toolkit rows and any other persisted code/module reference, including archived rows.

The JSON report contains tool IDs, lifecycle/assignment metadata, code digests and conservative reference flags.
It never returns source, object keys, credentials or free-text review evidence. Known legacy `metadata` column
spelling is inspected without migrating the database; missing lifecycle columns are explicitly unknown. A module
that was not read, failed its hash check or could not be read blocks source completeness. Identical module hashes
are read once; database query count stays fixed as tool count grows, with one blob read per distinct module.

Every executable source needs owner review because a static JavaScript scan cannot prove absence of dynamic raw
credential access. Keep that evidence in a private operator manifest with exactly `version` (1), `inventory_sha256`,
`reviewed_by`, `change_id`, and `tools`. Each tool review contains exactly `tool_id`, `source_sha256`, `decision`
(`migrated_to_host_client`, `no_raw_access`, or `retired`), and `evidence`. Host-managed native API definitions do
not need a JavaScript review entry. A retired tool must be unavailable, archived and unassigned. A migrated tool
must use the host client and have no raw/RPC/dynamic references; ambiguous source requires an explicit owner
`no_raw_access` review. Neither source nor secrets belong in manifest evidence.

Re-run the command with `--review-manifest <private-manifest.json>` for one tenant. A changed code digest,
assignment/lifecycle snapshot, missing review or invalid decision makes the command fail with exit status 1. A
successful review prints only a manifest digest and eligibility for that **requested tenant at that snapshot**.
It does not establish fleet or consumer completeness. Before setting the installation-wide flag false, enumerate
and review every supported tenant/consumer, refresh these reports immediately before delivery, and qualify saved
normal workflows. `integration.client` callers automatically use the new host-managed SDK on the new runtime;
raw callers must be revised through the existing Tool/Toolkit validation and save/import flow. Source-review
eligibility alone does not establish runtime/workflow readiness or change tenant state.

### Retire a verified tenant's raw sandbox capability

After the guard-aware Deno or SugarBun composition is adopted, ordinary successful `Tool.run` executions retain
source/configuration/metadata hashes, runtime, call ID and authenticated actor ID. They store no arguments, results,
source or credentials. An observed raw call is sticky for that source revision and blocks retirement. Changing
source, module identity or configuration requires a fresh successful workflow; an inventory or assignment change
while activation waits makes the old review stale. New tools do not receive legacy grants. Capturing a successful
run is necessary evidence, not exhaustive proof of arbitrary JavaScript or every user's workflow; owner review
must still qualify intended behavior. A proof-storage outage leaves a completed tool result intact and blocks
retirement until a later verified execution produces a proof.

Apply migration 0393 before serving the new runtime. Update every serving and launchable role to a guard-aware
composition, or stop and disable it; drain older in-flight executions. Keep the exact source/image/task evidence
and approval reference in a private rollout receipt. It contains `contract_version` (1), `tenant`, UTC `observed_at`
ending in `Z`, `inventory_complete` (true), `old_launch_paths_disabled` (true), `old_inflight_executions` (0),
`required_roles`, `roles` and `external_approval_reference`. Every role contains `role`, `runtime` (`deno` or
`sugarbun`), exact 40-character `source_sha`, `image_digest` (`sha256:` plus 64 hex characters), `reader_capability`
(`sandbox_raw_credentials_v1`), unique `running_tasks`/`pending_tasks`, empty `old_tasks`, and
`stopped_and_disabled`. A stopped/disabled role must have no tasks and may report null reader capability rather
than claim its old image supports the new guard. Roles must exactly cover the declared required-role inventory.
The receipt must be less than 15 minutes old and match the requested tenant. Its exact file-byte digest is required.
These checks validate an operator attestation; they do not query or prove cloud inventory. Local tests do not
establish any consumer's hosted rollout.

Refresh the exact-source manifest against a current inventory, then run one explicit tenant action:

```bash
PYTHONPATH=. uv run --locked python agentflow_core/scripts/sandbox_credential_inventory.py \
  --tenant TENANT_NAME --read-module-blobs --review-manifest PRIVATE_REVIEW.json \
  --runtime-rollout-receipt PRIVATE_ROLLOUT.json \
  --runtime-rollout-sha256 SHA256_OF_EXACT_ROLLOUT_BYTES --retire-raw-credentials
```

Missing/mismatched/stale source, review, serving-role evidence or current workflow proof refuses the action. Only
legacy sources explicitly archived, unavailable and unassigned with a `retired` review decision can omit a workflow
proof; host-managed native API tools need no JavaScript proof. Each active serving runtime needs its own matching
workflow proof. The transaction writes the tenant retirement receipt and hash-only audit together, without changing
saved source or credentials. It retains hashes of the source inventory, review, workflow proofs and rollout receipt;
repeating a completed action returns its existing receipt. The audited actor is the operator CLI service identity,
with reviewer/change-reference digests retained separately, not a fabricated authenticated human identity.

Tool and assignment mutation triggers serialize against that tenant policy row. Later edits or newly created tools
cannot re-enable raw exports. Both bridges bind admission to the executed source/configuration/metadata and saved
ID, so a cached old revision cannot retrieve credentials after the saved definition changes. Retired raw calls
receive `INTEGRATION_RAW_CREDENTIALS_RETIRED` before credential lookup. Neither setting the global flag true nor
using the other sandbox backend bypasses the persisted retirement. There is no command to reactivate it.

Admission binds the trusted execution tenant explicitly and rejects a conflicting signed principal or actual
database name. The bridge checks policy/source before lookup and rechecks them before handing credentials to
the sandbox. No database connection is held across credential lookup; a concurrent retirement or source edit
refuses the final handoff, including with a single-connection pool.

Deno and the isolated SugarBun port have local native-worker/SDK plus PostgreSQL admission proof. The newer Linux
AsyncWorker composition still needs its own complete consumer qualification, and hosted inventory, adoption and
retirement remain unverified. Do not treat an empty local inventory or a well-formed receipt as fleet completeness.

### Native Bedrock Claude chat transport

Bedrock models whose resolved ID names `anthropic.claude` use the native asynchronous Converse adapter. Other
Bedrock families retain the existing transport until independently qualified. The adapter uses the shared HTTPX
pool, AWS SDK SigV4 signing/event framing, explicit source region and exact model/profile ID; bearer credentials
remain supported. Platform IAM credentials are resolved once and that same frozen material identifies both the
payer version and the outgoing request. No provider credentials belong in logs or request snapshots.

The adapter preserves signed/redacted thinking, resolved base64 media and native Converse media blocks, tools,
cache markers and TTL-specific usage. Usage/headers remain separate provider evidence; they are not model output.
Only the service owns retries, admission and settlement. HTTP rejections retain their HTTP status cause; accepted
stream errors, missing/duplicate final receipts, malformed cache counters and cancellation close the response
without inventing a successful request or closing the shared client. Qualifying fixtures use HTTPX MockTransport
and AWS-framed synthetic events; no provider or customer-data calls are made by those tests.

The supported executable-code paths are:

- Authored tools: Tool/Toolkit validation discovers exports and permissions; save persists inline `function_code`,
  configuration and grants. Runtime catalog hydration creates the tool executor, which binds one host bridge to
  the selected tenant and tool configuration before dispatch.
- Imported toolkits: `customer_toolkit_service` archives immutable module bytes and persists a module digest/locator
  on each tool. `load_module_source` verifies that digest; the inventory follows the same reference once per digest.
- SDK clients: `integration.client` calls host `integration.request`; the host resolves saved integration policy and
  credentials, injects auth and returns redacted API data. Deprecated `integration.credential` remains a separately
  logged/gated method during migration. Direct host RPC references are included in the source-review classification.
- Native custom API definitions already call the host integration runtime and contain no customer JavaScript.
  Python analysis/Pyodide, MCP transports and trusted Python extension implementations are separate execution paths;
  an inventory of persisted JavaScript does not claim to review those host implementations or their credentials.

Inventory digests bind the explicit tenant, source revision, complete saved execution configuration/module metadata,
and assignment/lifecycle snapshot. Identical seeded IDs or source bytes in another tenant cannot reuse a review.

Scoped configuration PUT uses optimistic concurrency with the same transaction
lock as budget PATCH. Read the override's `lock_version` and send it as
`expected_lock_version` when replacing the document; an absent override uses
version `0`. Omitting the field is create-only. A stale save returns HTTP 409
without changing the document, audit trail, or funder policy queue. Reload and
reapply the intended edit before retrying.

Tenant runtime, discovery/migrations, and provisioning now resolve PostgreSQL
through `DatabaseEndpoint`. Complete `AURORA_*` settings take priority over
`DATABASE_URL`; complete `POSTGRES_*` settings are supported when neither is
configured. If legacy `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, or
`POSTGRES_PASSWORD` is also supplied, it must agree with the selected runtime
endpoint. Conflicts fail before connection so provisioning cannot migrate one
server and bootstrap another. Remove conflicting deployment overrides before
adopting this release. No tenant database or stored configuration is rewritten.

Approval administration reports durable, published approval artifacts from the
current tenant database. Dashboard and per-tool statistics use one aggregate
query, without loading approval arguments or history into the application.
`total_today` means requests created within the current UTC calendar day;
response-time averages include only known lifecycle durations, including zero
seconds, and use deadlines for timeouts while excluding orphan discovery time.
Non-conversation ephemeral approvals still execute but do not enter these durable
administrative metrics. A failed durable read returns HTTP 503 rather than
process-local or fabricated zero counters. No saved approval state is migrated.

`APPROVAL_REDIS_POLL_INTERVAL_SECONDS` defaults to `0.5` and must be finite and strictly positive; invalid values
fail installation startup before pollers begin.

Approval waiters are bound to the canonical database tenant at registration, including
configured standalone installations. An unbound context-only caller cannot inspect
local waiters. The shared Redis poller settles each request under its recorded tenant
and a maintenance service principal, restoring the poller's prior context afterward.
Request-bound deployments keep their existing tenant Redis keys. Standalone installations
that previously registered approvals without a tenant ContextVar used `_global` keys;
drain those live waiters before mixing old and new replicas. Do not copy global approval
keys into tenant namespaces or reset durable approval artifacts. Existing orphan/timeout
reconciliation remains available for interrupted runs; retry the original operation
through its normal approval flow after confirming its prior outcome.

### Platform LLM API key authority

`PLATFORM_LLM_API_KEY_SOURCE` selects the installation's API key authority:

- `secrets_manager_then_environment` preserves existing genuine-absence behavior: a Secrets Manager
  `ResourceNotFoundException` permits the provider's documented environment key. Hosted deployments that keep
  platform keys in Secrets Manager set this (or `secrets_manager`) explicitly.
- `secrets_manager` never falls back to environment API keys. A missing secret means no platform API key.
- `environment` skips Secrets Manager entirely. This is the default, so an installation without AWS credentials
  never reaches Secrets Manager for provider keys.

Access denial, AWS credential/transport failure, malformed JSON and missing/invalid `api_key` values raise
`PlatformSecretUnavailable`. These failures are not negatively cached and cannot silently change the payer to an
available environment key. Only genuine absence receives the short negative cache. Successful secrets retain the
existing rotation TTL and explicit cache invalidation behavior. Errors and logs omit secret names, values and AWS
response text. Source selection is installation configuration, separate from tenant BYO/platform mode. It selects
API key sources; Bedrock's independently configured IAM credential-chain authentication remains supported.

Before changing an installation's source selector, verify the chosen authority has each required provider key and
record the intended billing identity. Selecting `environment` is an explicit operator decision, not automatic error
recovery. No hosted source-selection settings have been changed by this implementation.

### Migration lock and statement limits

Core Alembic migrations commit each revision and its version-row update together. A later revision's failure rolls
back that revision, releases its locks and leaves earlier completed revisions committed. Re-running the same upgrade
resumes from the recorded head; it does not replay those completed revisions. Historical migration files and the
reconciled-history equivalent-revision planner (`migrations/reconciled_history.py`) remain unchanged.

`AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS` defaults to 5 seconds and must be positive. It bounds how long a DDL
statement waits for a conflicting chat/worker transaction rather than queuing indefinitely behind it.
`AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS` defaults to 1800 seconds per SQL statement, not per migration or tenant
batch. The default of 30 minutes accommodates slow backfills more conservatively than a short request timeout. For an
identified longer index/backfill, set an explicitly reviewed larger value, or 0 to disable the statement limit for
that maintenance invocation. PostgreSQL's maximum supported seconds value is 2147483. Individual revisions may impose
stricter local limits; review those before planning a long operation.

These settings apply only to dedicated migration connections and generated offline SQL. Existing PostgreSQL URL
options are preserved. Migration startup applies the defaults before beginning migration transactions; it does not
accidentally open an outer transaction around all revisions. A revision's `SET LOCAL` limits expire at its commit.
Run generated SQL on a dedicated migration connection, never on an application pool checkout.

On lock/statement timeout, stop the rollout, inspect and drain the conflicting workload or review the slow backfill's
maintenance budget, then re-run the same supported tenant migration command. Do not stamp the target revision, reset
tenants or assume the whole pending batch rolled back. Read the actual recorded head first. Automatic retries are
intentionally avoided here: repeated blocked DDL would requeue locks against live traffic before the operator has
resolved the cause. Explicit connection or transaction manipulation inside a historical migration can have its own
commit semantics; this policy does not rewrite immutable history or claim arbitrary external side effects roll back.

Tenant selection also checks any bound execution tenant and rich authenticated principal tenant against the selected
canonical database/cache tenant. A disagreement fails before database admission or cache lookup; a configured
standalone tenant cannot silently outrank a different request or worker identity. Explicit standalone TENANT/URL
configuration remains supported when no conflicting identity is bound. Worker service-principal and database tenant
contexts must agree. TenantProvisioner's explicit control-plane admin connections remain separate from business
lookup, and its HTTP target/authority checks remain unchanged.

System-agent convergence preserves tenant-owned `reasoning` and `include_reasoning`. A code-owned model change
that cannot honor an existing saved choice fails the system-agent bootstrap step before any system-agent row is
converged. It never clears that choice or substitutes a model default. Before retrying, retain a compatible code
model or have the authorized tenant administrator explicitly update the saved reasoning configuration; rolling
back to the compatible code model preserves the stored choice. No automatic saved-state rewrite is performed.

Prompt snapshot convergence batches metadata reads, ownership validation and persistence across target agents.
Unchanged configurations and owned blocks retain their revisions and timestamps; changed blocks retain their
previous payload. Convergence still acquires the ordered agent advisory and parent-row publication locks before
reading mutable prompt state. Those locks preserve a concurrent administrator's committed composition and body;
this batching change does not claim to eliminate tenant-wide bootstrap lock contention.

Legacy `read_kb_document` pages without published `source_text` reuse extracted text within a worker event loop
when the indexed original has an exact SHA-256 identity. Every page still resolves current assignment and read
authority before reuse. The first load verifies that checksum; tenant, KB incarnation, document, object key,
checksum and source filename isolate reuse, and a newly published checksum selects a new extraction. The existing
single-flight cache retains at most 16 texts of at most one million characters for five minutes per live event
loop. Larger texts and legacy rows without a SHA-256 remain readable without caching. This adds no object-store
writes or permissions. Reindex/backfill into durable published `source_text` remains the long-term migration;
this local optimization does not prove all hosted legacy sources have been migrated.

Approval records now carry `arguments_editable`. Upgrade the API and approval workers together, or drain
pending approvals before running mixed versions. Existing pending records can be approved as displayed.
Changing arguments on a preflight-checked request requires declining it and requesting a fresh preview.

Scoped resource bindings and runtime decisions are projections of one ordered reducer. The runtime decision
retains disabled state and provenance; the compatibility binding catalog omits removals. Runtime authorization
applies the decisions, including denials, before exposing catalog resources.

| Binding action | Document | Enablement |
| --- | --- | --- |
| `add` | Replaces the prior document | Explicit `enabled` wins; otherwise enabled |
| `override` | Merges the prior nonremoved document; starts fresh after removal | Explicit `enabled` wins; otherwise inherits the prior state |
| `remove` | Not inherited by a later override | Disabled |

Knowledge-base removals are terminal for the remaining descendant path, as declared in the scoped resource
strategy registry; a child add or override cannot restore that KB. Other resource types retain their existing
explicit reenablement behavior. Both effective binding documents and decisions now discard fields from a removed
document before applying a later override. The raw binding history remains available for provenance.

Bundled `view_file` uses the service-auth contract for authorized native visual evidence. It reads tenant-scoped
stored files and prepares their pixels for the model using the existing attachment/KB access checks. Its
foreground execution no longer depends on the unrelated `INTERNAL_API_TOKEN` integration credential. Internal-auth
tools and background execution require an available installation-owned proxy. A host installation supplies that
capability and reads its own API credential. Upgrade the Core package and matching extension together for background jobs. Code-owned tool catalog convergence records the corrected declaration on the
next normal authorized bootstrap.

### Catalog creation provenance

New audited catalog creates retain an append-only, content-free creation receipt in `catalog_origin_receipts`.
Tool, skill and custom artifact draft saves bind the receipt to the locked persisted draft and its conversation,
inside the same transaction as catalog creation, assignment, review completion and audit. Receipt failure rolls
back the save. Concurrent retries return the existing resource without creating another receipt. Reusing an
archived resource ID for a new creation adds a new receipt; later definition edits retain their original creation
link, with mutation history kept in the existing audit log.

`catalog_api` means a direct catalog create, including SDK callers; it does not establish use of the Settings
browser. `chat_draft` establishes a persisted draft link. Model attribution is recorded only when the verified
source turn has exactly one distinct successful model in the usage ledger. Missing or multiple-model evidence is
explicitly unknown; the configured model is never substituted. This is source provenance, not model quality or
safety approval. Local test receipts do not establish hosted adoption.

The admin-only `GET /api/v1/catalog/{resource_kind}/{resource_id}/origin` supports tools, skills, artifact types,
agents and prompt blocks and applies their existing catalog visibility. Tool/skill/artifact IDs retain UUID
validation; agents use their exact string IDs and prompt blocks their canonical slug. An agent-owned prompt read
passes `owner_agent_id`; it never inherits a shared block's creation receipt merely because the names match.
Settings shows retained creation details in the selected agent and Prompt Builder inspector as well as tools.
Prompt owner scope and current admin authority are checked on every read; inaccessible/deleted resources differ
from accessible historical resources with no creation receipt.
A source conversation link appears only while the caller can read that conversation. Receipts retain IDs and a
creation-definition hash after source deletion, without retaining its content, title, source code or credentials.
Older resources are explicitly unrecorded; this migration does not invent origins or backfill historical model
claims. Creation paths that do not yet use the audited catalog seam remain outside this receipt coverage.

Agent provenance can additionally expose a content-free `authoring_reference` to a retained Lab review or evaluation.
This requires the server-captured initial-configuration receipt, the server-owned origin and current source access.
Lab links verify the immutable promotion part's SHA and exact selected evidence; evaluation links reuse the private
preview ACL and an indexed candidate-existence probe rather than hydrating answers. Older inherited metadata alone,
a deleted/malformed source and an inaccessible source yield no link. The selected candidate's model and current
agent LLM settings never establish the authoring model. Ordinary clones drop `agent_lab_origin`, `evaluation_origin`
and `initial_configuration`; a genuine new adoption captures its own lineage. No historical source is backfilled.
These detail reads use bounded queries and contain no mutation, provider traffic or source/credential payload.

### Opt-in asynchronous tenant provisioning

Existing operator POST callers retain the synchronous `200 TenantProvisionResponse`. A caller can send
`Prefer: respond-async` to the same `/internal/tenants/{tenant}/provision` route. The server honors it only when
`AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED=true`; otherwise it performs the existing synchronous request.
With the worker enabled, a client that expects HTTP 200 waits for the same durable operation. Disconnecting that request leaves the queued or running operation available to the worker.
The default is false. Scope and exact signed-tenant requirements are unchanged. A tenant-bound machine token
with `agentflow:tenants:provision` can also read the existing provisioning-readiness endpoint; tenant-admin
read access remains supported. Customer administrator permission does not grant provisioning or teardown.

An honored preference returns `202`, `Preference-Applied: respond-async`, `Retry-After` and a relative `Location`
for `/internal/tenants/{tenant}/provision-operation`. The body identifies the durable operation and its current
state. Poll that authenticated operator endpoint, verifying the same `operation_id`, for `queued`, `running`,
`failed` or `completed`, the last phase, a content-free error code, and the normal result on completion.
Completion means the requested options completed: callers that explicitly skip migrations must not interpret
that as full tenant readiness. The existing `provisioning-status` response still separately reports readiness.

HTTP acceptance creates only the database and its durable queued receipt. S3, migrations, model defaults,
bootstrap and registration run in the control-plane worker. The queue uses the existing per-database
versioned database-comment receipt (with read compatibility for `agentflow.provisioning` GUC receipts); it introduces
no tables in the admin database and requires no schema migration. A bounded keyset catalog page reads at most 100
marked database records through one admin connection;
polling never opens a connection in each tenant database. Completed/failed receipts cannot starve later pages.
Executing an operation opens one target-database catalog connection after creation, alongside the existing admin
lifecycle-lock connection. All comment writers use the same tenant-database advisory transaction lock; PostgreSQL
advisory locks in different databases do not coordinate. Each metadata write takes that lock, reads the latest catalog
record and writes its comment in one transaction. The model-default update and its receipt remain atomic on the
existing asyncpg connection. Membership and provisioning updates preserve each other's fields and the human comment.
Each worker executes one operation at a time. Multiple workers coordinate through the existing tenant-specific
session advisory lock, which teardown now also acquires before storage or database deletion.

Enable the setting on API replicas that may accept the preference and on the intended worker deployment, with
its existing installation provisioning credentials. The normal worker/both ASGI roles start this lane. A dedicated
operator process can drain it independently of ASGI tenant startup, including the first tenant:

```bash
AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED=true \
  uv run python -m agentflow_core.workers.tenant_provisioning_worker
```

Matching queued/running submissions return the same operation even while a worker holds the lifecycle lock.
Different pending options receive 409. A failed operation requires explicit POST retry with the same options,
retaining its ID and one-time model-default receipt. Worker interruption leaves queued/running catalog evidence;
a new worker resumes it after the old database session releases its lock. Migration subprocesses are terminated
and drained before a cancelled owner releases that lock. Live teardown cannot race a provisioning stage; it
receives 409. An authorized teardown after the worker stops removes the queued receipt with the tenant database;
a stale worker snapshot cannot recreate it.

This endpoint reports the current operation, not an immutable job-history API. An explicit legacy rerun or later
operation may supersede a completed ticket; pollers must reject an unexpected ID rather than attribute another
operation's result. CLI and Lambda-style direct `TenantProvisioner` consumers remain synchronous. Existing
installations' unknown operator clients are not inferred migrated from local source searches. The load harness
requests the preference, accepts legacy 200, and waits for its matching 202 result before seeding; failure or
poll timeout leaves the durable operation ID in its ownership ledger for reconciliation.

Roll out compatible control-plane workers before enabling async admission. For rollback, stop new async
admission and keep a compatible worker draining/reconciling queued operations before retiring that worker or
reverting receipt readers. Do not delete receipts or mark failed stages complete. Restores must retain database
settings, as described above. The existing CREATE DATABASE/first-receipt crash window and ownership-unknown
adoption rules still apply. No cloud deployment, worker enablement, hosted inventory or consumer adoption is
implied by local PostgreSQL/HTTP/benchmark fixtures.

### Tenant registry configuration validation

`agentflow_core.config.tenant_database.TenantDatabaseRegistrySettings` owns the frozen validated
installation group for registry admission, cache capacity, eviction and shutdown.
The previous `agentflow_core.database.tenant_registry` import remains available.
`from_env()` preserves existing boolean spellings and integer parsing; constructing
a record explicitly does not read the environment. NaN, infinity, nonpositive
cache capacity and out-of-range clocks refuse startup with the setting name.
The implicit tenant limit still derives from physical pool capacity and process
admission; an explicit tenant limit remains authoritative. Disabling the registry
still permits an above-pool admission override for the existing rollback path.
No stored tenant setting, credential, pool default or saved data is changed.
Broader application settings/SDK credential environment consolidation is separate.

### Budget, request-capture and reporting switches

`LLM_BUDGET_PER_USER_ENABLED_DEFAULT`, `LLM_REQUEST_SNAPSHOT_ENABLED` and
`USAGE_METRICS_SHARED_GATE` use the canonical boolean parser. Values `true`, `1`,
`yes`, `on` and `false`, `0`, `no`, `off` are accepted case-insensitively with
surrounding whitespace. Unset or blank selects the documented default: user
budget defaults and request snapshots enabled; optional unmanaged reporting gate
disabled. An unrecognized value now refuses startup rather than silently
turning the setting off. Use explicit `false` to disable a default-enabled
setting. Changing the user-budget default does not rewrite existing persisted
budget policies; it applies when resolving the default template.

### Request snapshot manifest writes

`LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED` (default `false`) makes captures
write per-piece manifests, storing each message once per tenant, instead of
whole-request blobs. Every release from the one that adds the manifest columns
reads, applies, composes and reaps both formats.

- Enable it in an environment only after every pod there, including outbox and
  scheduled-job workers, runs that release or a later one. An older pod cannot
  apply a manifest outbox row or read a manifest snapshot.
- Once manifest rows exist, never deploy a release older than that one. To back
  out, set the flag to `false`: new captures return to whole-request blobs and
  every pod keeps reading and reaping the manifest rows already written.
- The reaper treats both formats alike: it deletes snapshot rows by age and then
  blobs whose `last_referenced_at` is older than retention plus the two-day slack
  and that no surviving snapshot references, so turning the flag off or on never
  frees a blob a stored snapshot still needs.

`GOAL_BACKGROUND_JOB_MAX_ATTEMPTS` is a positive integer (default `3`). Zero is
not a disable switch: a failed goal wake must be able to settle through the
existing durable retry/terminal-failure path. Invalid values now refuse startup
rather than failing while that wake is already processing. Existing goal
reconciliation settings with explicit zero-disable semantics are unchanged.
