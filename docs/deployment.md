# AgentFlow Deployment Guide

This guide covers running AgentFlow locally, in Docker, and as a
multi-process container deployment. There is no `agentflow db upgrade` CLI in this backend repo; use
the Make targets and scripts below.

## Shared Core alpha delivery

All Honeycomb and Syncly Core alpha work branches from and targets `alpha/shared`
in canonical `esconsulting-io/agentflow`. Fetch the branch before starting. Stable
upstream work uses the default branch; SDK prereleases follow their separate process.
Neither alpha version ordering nor commit ancestry alone proves that another release
line's behavior survived.

Follow the current [shared alpha release workflow](https://github.com/SynclyUS/syncly-engineering-plugin/blob/main/organization/skills/agentflow-alpha-release/SKILL.md)
and its publication/pin reference directly from `main`; installation is not required.
This supersedes older repo-local instructions permitting release from any branch or
using the legacy Syncly integration branch as a publishing source.

Before selecting a release:

1. Read Core and both consumer repositories' current instructions, pins, manifests,
   compatibility receipts and workflows. Required baselines include both adopted
   releases, the latest alpha on each legacy line, the latest shared alpha, the
   fetched shared head, and any unreconciled legacy branch work.
2. Run the workflow's read-only lineage checker against every required baseline.
   Review complete two-tree patches and classify removals, replacements, configuration,
   dependencies and migrations. Preserve both consumers' behavior; intentional removals
   require explicit reviewed scope. Preserve historical migration bytes and prove both
   populated upgrade paths on disposable databases. Do not reset or stamp tenants.
3. Verify Core checks, release contracts, an unpublished installed sample wheel and
   both consumer compositions. Record the reviewed candidate tree and recheck the
   eventual merged head against it. Stop for missing evidence or failed compatibility.
4. Immediately before tagging, refresh all baselines and `origin/alpha/shared`.
   Publish one unused immutable alpha from only its exact verified merged head through
   `.github/workflows/alpha-release.yml`. Never move tags or replace release assets.
5. Prepare separate adoption PRs for requested consumers against that same shared
   release. `agentflow-package.lock` selects the exact version without `v`; retained
   `agentflow-source.lock` is a separate legacy source-mode pin. Verify each requested
   composition against the published artifacts and its current PR head.

A merge that automatically deploys is a rollout action. Syncly extensions `main`
merges start qualification, immutable image publication and the monitored dev-next
infrastructure rollout; Core merge or alpha publication alone does not deploy Syncly.
Follow the current consumer publishing workflows, including exact-digest verification
and reviewed recovery paths. Never dispatch infrastructure directly. Honeycomb adoption
and promotion remain separate; do not change an unrequested consumer pin.

Report Core PR/merge, shared alpha publication, per-consumer pin/merge, image publication,
infrastructure rollout and live verification separately, including exact source SHAs,
hashes, run URLs and unresolved checks. Preparing a release does not authorize merge or
deployment. Production promotion requires explicit authorization. `CLAUDE.md` links here;
maintain canonical instructions rather than duplicating them.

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
   DEV_USER_ID=local-dev
   TENANT=agentflow
   TENANT_NAMES=agentflow
   PREWARM_TENANTS=agentflow
   ENCRYPTION_KEY=...   # openssl rand -hex 32; needed to save tenant secrets
   ```

   Docker Compose points the API at its Redis service. A host-run server also
   needs `REDIS_URL=redis://localhost:6379/0`: budget admission is fail-closed,
   so every LLM request is refused with `503` until Redis is reachable.

4. Start Postgres, Redis, and the hot-reload API:

   ```bash
   make dev-db
   make db-migrate-docker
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

6. Send a first chat: see [First chat](../README.md#first-chat) in the README.

Each tenant database owns its own accounting; there is no shared installation
database. `/ready` returns `200` once the application has bootstrapped, the
tenant database is reachable and fully migrated, and every pre-warmed tenant is
ready. Otherwise it returns `503` with a `reason`. Prices come from the reviewed
code-owned catalog: no catalog refresh, snapshot poll, or pricing-table lookup is
needed to serve them, and a price change is a code release.

### Code-owned standard pricing

Future attempts use reviewed JSON prices from `framework/llm/catalog/models.json`,
`framework/llm/catalog/operations.json`, and registered code-owned extension ModelSpecs.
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
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn main:app --reload --port 8000 --log-config config/uvicorn_logging.json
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
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python scripts/db_migrate.py
```

## Production Deployments

AgentFlow ships as one Docker image (`Dockerfile`). Your deployment tooling
owns the infrastructure; this repository does not. A rollout has these steps:

1. Build the image from this repository (or publish it with
   `.github/workflows/publish-image.yml` in a repository configured for it).
2. Run the tenant-aware migration task from the same image:
   `python scripts/migrate_tenants.py`. Use a strict-maintenance rollout (stop
   the API and worker services, migrate, then start the new image) unless every
   migration in the image is safe against the running revision; destructive
   migrations always require it.
3. Start the API and worker services with explicit `WORKER_MODE` values (see
   [Process roles](#process-roles)).
4. Smoke-test `/health`, `/ready`, and a versioned API route after rollout.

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

These rows represent ambiguous post-dispatch outcomes. They intentionally keep
their admission hold and are never converted into estimated spend or deleted by
the stale-attempt worker. Alert on them and retain the evidence; provider-cost
reconciliation is outside this phase.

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
python -m framework.database.tenant_provisioning <tenant>
```

That command creates and hardens the tenant S3 bucket, creates the PostgreSQL
database, runs Alembic migrations, and bootstraps system data. It does not
restart application services. Tenant bootstrap does not require an Auth0
Management API client or an AgentFlow machine token; Auth0 organization setup
and membership remain separate identity-plane operations.

`.github/workflows/provision-tenant.yml` runs the same command through a
separate deployment workflow, for installations configured for it.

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
`is_memory_checkpoint_compatible` rejects them. Two costs follow, both scoped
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
A chunk that times out fails the whole summarization for that turn: the turn
degrades to the recent tail plus a dropped-history notice, no checkpoint is
written, and the next compaction retries the rebuild. Raise the timeout only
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

**Response-chain reset wave.** Persisted response-chain state is now
`provider` + `response_id` + `model`; older images wrote only the first two.
Every such value deserializes to `None`, so the chain cannot be resumed. On a
non-regenerate chat request the endpoint clears the root state and logs a
WARNING with event `chat.response_chain_malformed_state_cleared`; scoped sub-agent states
simply return no chain and are overwritten on their next successful turn. The
effect is one chain break per conversation: that turn replays canonical history
in full and stores a new chain id at the end of it. The break is harmless but
visible in logs and in provider input-token counts for that one turn.

**What to watch.** During the first hours after promotion, expect and confirm
that these subside:

- Summarizer call volume and latency. A spike in calls to the summarizer model
  and in chat request latency is the expected shape of the wave. It must decay
  as conversations re-checkpoint; a flat, non-decaying rate means checkpoints
  are not persisting, not that the wave is still draining.
- The chain-reset log line (`chat.response_chain_malformed_state_cleared`). It
  should fire at most once per conversation and trend to zero. Every state the
  deserializer rejects -- the expected pre-provenance shape and a genuinely
  corrupt value alike -- takes the same recovery and logs this one line, so a
  rate that does not decay is the signal to investigate, not the first spike.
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
- `.github/workflows/provision-tenant.yml`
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
| `REDIS_URL` | Yes | API, workers | Shared Redis for budget admission, rate limits, and cancellation. LLM requests are refused with `503` while it is unset or unreachable. |
| `ENCRYPTION_KEY` | Yes | API, workers | 64 hex characters (`openssl rand -hex 32`). Encrypts tenant secrets: provider keys saved through the API, external API keys, MCP OAuth tokens, Slack credentials, toolkit secrets, and run-completion callback signing secrets (a chat request with `callback_url` is refused with `503` without it). |
| `DB_HEALTHCHECK_DATABASE` | Optional | API | Database used by `/ready` before a tenant is bound. Defaults to `postgres`; it does not exclude that database from tenant discovery. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional | API, workers | Per-tenant SQLAlchemy pool budget per process. Worst-case slots are roughly `replicas * warm tenants * DB_POOL_SIZE` held while idle, plus `replicas * bursting tenants * DB_MAX_OVERFLOW` borrowed during bursts (overflow connections close on return), plus one readiness slot per process. Defaults: `5` and `10`. Size against ~80% of the server's `max_connections`; past that, add pgbouncer rather than lowering tenant capacity. Pool env vars are strict: malformed values fail startup instead of silently falling back. |
| `USAGE_METRICS_DEADLINE_SECONDS` | Optional | API | Opt-in deadline for `GET /api/v1/admin/usage/metrics`, including principal-name enrichment. The report runs 28 aggregate queries on at most 4 sessions: 2 queries per session (14 pool checkouts), or 1 query per session (28 checkouts) when `DB_TENANT_REGISTRY_ENABLED=true`. A nonempty user rollup adds at most one batched profile query and checkout. Unset, empty, or `0` (default) means no deadline: a slow or overlapping report returns `200`. A positive number of seconds covers all reporting-gate waits, pool waits, aggregate queries, and profile enrichment in one budget; a report still unfinished then is cancelled and returns `504` with `Retry-After: 30`. Negative or non-numeric values fail startup. The same deadline applies to `GET /api/v1/admin/usage/latency-stages`. |
| `USAGE_METRICS_SHARED_GATE` | Optional | API | Opt-in connection bound for `GET /api/v1/admin/usage/metrics`. `false` (default): R overlapping reports use up to 4R pool connections. `true`: aggregate and principal-profile reads for overlapping reports in one tenant database share the same 4-session gate; combine this setting with `USAGE_METRICS_DEADLINE_SECONDS` to bound queue waits. Admission-leased tenant databases always share this gate. `GET /api/v1/admin/usage/latency-stages` uses the same gate. |
| `DB_POOL_PRE_PING`, `DB_POOL_USE_LIFO` | Optional | API, workers | QueuePool hygiene switches for stale sockets and idle-slot reuse. Both default to `true`. |
| `DB_TENANT_REGISTRY_ENABLED` | Optional | API, workers | Enables managed session leases, per-tenant/process admission, pool lifecycle metrics, and typed fast saturation. Defaults to `false`, preserving the prior QueuePool behavior for first rollout and rollback. |
| `DB_TENANT_ADMISSION_LIMIT`, `DB_PROCESS_ADMISSION_LIMIT` | With managed registry | API, workers | Maximum concurrent managed session leases for one tenant and the whole process. Defaults: `12` and `50`. The tenant value must not exceed `DB_POOL_SIZE + DB_MAX_OVERFLOW` (validated when the managed registry is constructed with `DB_TENANT_REGISTRY_ENABLED=true`; violating configs fail loudly. With the registry off the check is skipped, so a stale limit never blocks the `DB_TENANT_REGISTRY_ENABLED=false` rollback). Size it from demand: p95 concurrent in-flight turns for the busiest tenant x ~1.5 connections per turn, plus ~30% headroom; set the process value from the database connection budget described below. |
| `DB_ADMISSION_TIMEOUT_SECONDS`, `DB_BUSY_RETRY_AFTER_SECONDS` | With managed registry | API, workers | Admission wait before `DatabaseBusyError`; HTTP requests receive `503 database_busy` and `Retry-After`. Defaults: `1.0` and `1` second. |
| `DB_TENANT_IDLE_EVICTION_ENABLED`, `DB_TENANT_IDLE_TTL_SECONDS`, `DB_TENANT_SWEEP_INTERVAL_SECONDS` | Optional | API, workers | Idle engine eviction is separately opt-in. Defaults: `false`, `900`, and `60` seconds. Only engines with zero managed leases and zero checked-out connections are removed; disposal happens outside the registry lock. |
| `DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS` | With managed registry | API, workers | Bounded drain for active session leases and in-progress engine initialization before engine disposal. Default: `20` seconds. |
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
| `DEV_AUTH_BYPASS` | Local only | API | Must never be true in production. |
| `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES` | Production | API | Trusted issuer/audience CSV for user JWTs (`issuer\|audience[;audience]`). Load-bearing for `/api/v1` routes. |
| `AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES` | Production | API | Trusted issuer/audience CSV for machine-to-machine JWTs. Load-bearing for internal service calls. |
| `AUTH0_M2M_REQUIRED_SCOPE` | M2M | API | Required scope claim on M2M tokens. |
| `AUTH0_M2M_DELEGATION_REQUIRED_SCOPE` | M2M delegation | API | Additional scope required when a verified M2M token carries signed namespaced `actor_user_id`, `actor_issuer`, and `actor_provider` claims. Defaults to `agentflow:delegate`. |
| `AUTH_SERVICE_ISSUER`, `AUTH_SERVICE_AUDIENCE`, `AUTH_SERVICE_JWKS_URL` | Migration | API | Optional AgentFlow Auth service JWT verifier. Matching issuers are verified against the auth-service JWKS; other issuers keep the legacy Auth0 path. |
| `DD_TRACE_ENABLED`, `DD_LLMOBS_ENABLED`, `DD_LLMOBS_ML_APP` | Optional | API | Use lowercase `DD_LLMOBS_ML_APP`. |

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

Capacity admission is non-blocking. A job that cannot start remains queued in PostgreSQL and is reconsidered by the
normal poll loop. Under contention, tenant names receive FIFO turns, so a tenant can start one job before rejoining
behind other waiting tenants. Rollback requires no data migration: restore the earlier worker image and review the
setting because that image interprets the same variable as a per-tenant limit.

DogStatsD reports `worker.batch.background.capacity`, `active`, `waiting_tenants`, `deferred`, `admitted`, `wait_ms`,
`lease_hold_ms`, and `active_by_tenant`, plus `worker.batch.oldest_queue_age_ms`,
`worker.batch.stale_jobs_recovered`, and `batch.job.claim_not_acquired`. Tenant and operation tags are bounded domain
dimensions; job IDs are never used as metric tags.

### Managed tenant database capacity rollout

The managed registry is an incremental runtime control; it does not change schema or pool defaults. Roll it out in
two reversible steps:

1. Set `DB_TENANT_REGISTRY_ENABLED=true`, leave idle eviction off, and choose admission limits. A safe tenant limit is
   at most `DB_POOL_SIZE + DB_MAX_OVERFLOW`. The process limit bounds concurrent leases, not connections retained by
   idle tenant pools. Without idle eviction, budget the PostgreSQL worst case as
   `replicas * retained_tenant_engines_per_process * (DB_POOL_SIZE + DB_MAX_OVERFLOW)` plus readiness, migration, and
   admin reserve. After idle eviction is enabled and observed, use the measured retained-engine high-water mark; do
   not substitute `DB_PROCESS_ADMISSION_LIMIT` for retained pool capacity.
2. After observing `database.admission.*`, `database.pool.*`, and `database.session.lease_hold_seconds`, optionally set
   `DB_TENANT_IDLE_EVICTION_ENABLED=true`. Start with the 900-second TTL and 60-second sweep unless workload data
   justifies a different value.

Saturation is intentionally handled before SQLAlchemy checkout: admission waits only
`DB_ADMISSION_TIMEOUT_SECONDS`, then the API returns a retryable `503` instead of inheriting the 30-second
`DB_POOL_TIMEOUT`. Do not set the admission limits above physical pool capacity; doing so reintroduces QueuePool waits.
This managed-registry rollout is the operational follow-up for concurrent-evaluation
`QueuePool limit ... connection timed out` failures; it must be enabled in the
deployment environment because the source default remains disabled for rollback safety.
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
DEV_USER_ID=local-dev
```

Production user calls use Auth0 bearer tokens. Internal machine-to-machine
calls use Auth0 M2M tokens plus the configured scope, and may pass the target
tenant/user context through the existing internal headers.

## Canonical Commands

```bash
uv sync --locked
uv run ruff check . --fix && uv run ruff format .
uv run pytest tests/unit -m "not slow and not real_api and not live" --no-cov
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow uv run python scripts/db_migrate.py
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow TENANT=agentflow uv run python scripts/migrate_tenants.py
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
cached tenant engine. Before setting `DB_POOL_SIZE=15, DB_MAX_OVERFLOW=0` instead of `5/10`, verify all replicas and
processes, warm/cached tenant counts, background/readiness pools, migration/other clients and actual server
`max_connections` with headroom. A local same-capacity benchmark alone does not justify that fleet setting.
The benchmark's fleet calculation includes one readiness slot per declared process, in addition to tenant
pools; knowledge-base vector reads and writes borrow tenant pool sessions. Account for migrations and other services through `--other-connections`; these cannot be inferred
from an application-only benchmark.
