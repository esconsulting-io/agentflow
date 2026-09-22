# AgentFlow Deployment Guide

This guide is the go-forward path for running AgentFlow locally, in Docker,
and in ECS. There is no `agentflow db upgrade` CLI in this backend repo; use
the Make targets and scripts below.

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
   ```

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

The provider model catalog and AgentFlow execution spend authority are installation-global.
For every non-local deployment, including a single-replica standalone AgentFlow installation,
set `AGENTFLOW_CONTROL_DATABASE_URL` to a dedicated PostgreSQL database on both the
application services and the migration task, and keep `DATABASE_URL`/`AURORA_*`
reserved for tenant application databases. The normal rollout command,
`scripts/migrate_tenants.py`, applies the dedicated catalog lineage once before
it discovers or migrates tenant databases and aborts the rollout if that step
fails. `make db-migrate-model-catalog` remains a local/recovery command, not a
manual deployment prerequisite. Local development may omit the global DSN; in that mode the catalog
uses the local JSON snapshot and cannot provide durable installation accounting. A
validated local snapshot is immediately servable after restart, but status
reports it as stale/degraded until a live refresh succeeds. With the global
DSN, each committed database head is also mirrored locally so a replica can
restore a validated last-known-good catalog during a transient database outage.
That mirror supports diagnosis and recovery, but `/ready` remains `503 control
database unavailable` because paid execution cannot capture billing identities
or rate cards while the authority is unreachable. An unreachable or unmigrated
configured database is a startup/load error when no valid local mirror exists;
it is never treated as an empty catalog. A newly migrated empty control database
is bootstrapped with a live validated catalog refresh before startup completes;
failure to produce that first snapshot fails startup closed. `/ready` also
returns `503 model catalog unavailable` whenever no fresh validated active
snapshot is installed, and control-database health requires the exact catalog
Alembic head `catalog_0004_provider_rate_cards`.
The installation-operator principal used for `POST /api/v1/llm/catalog/refresh`
and `POST /api/v1/llm/catalog/rollback` must carry the
`agentflow:model-catalog:manage` scope before rollout. Tenant-admin permission
alone intentionally grants read-only catalog status, not installation-global mutation.
The catalog lineage records its head in `model_catalog_alembic_version`, so its
migration metadata cannot collide with AgentFlow's main `alembic_version` table.
Replicas poll the committed global snapshot every 30 seconds by default; tune
that convergence bound with `MODEL_CATALOG_REPLICA_SYNC_INTERVAL_SECONDS`.
Persisted catalog schema changes use a reader-first expand/contract rollout.
`MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION` defaults to `7`; do not set it to
`8` until every serving replica's catalog status reports readable versions
`[7, 8]`. Deploying the reader does not activate the writer. After activation,
rollback may return to the compatible reader release but must not return to a
release that reads only schema 7. Treat changing the setting as a separately
authorized rollout action, not as part of an application image deployment.
LiteLLM supplies discovery, routing, deprecation, and capability metadata. It
does not own prices for direct OpenAI, Anthropic, Bedrock, or Google models;
those rates remain reviewed code-owned copies of first-party provider rate
cards. OpenRouter and xAI chat provider APIs own their respective receipt prices.
xAI TTS uses its reviewed provider-published rate card because that endpoint does
not return a lossless cost receipt.
Incomplete LiteLLM pricing does not remove a discovered model: availability is
retained with nullable pricing, and the request/accounting boundary must fail
closed if no authoritative price or receipt is available.

### Extension-owned Bedrock pricing

With `AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE=extension_primary`, an explicitly
authorized extension schedule prices its model uniformly across AWS source
regions. AgentFlow still captures `source_region` as request evidence, but use
the imported AWS rate-card path if the installation requires region-specific
prices.

Before dispatch, AgentFlow captures the exact extension profile's immutable
rates and provenance. The shared funder admission path estimates the hold from
the assembled request and output allowance using those captured rates. Each
retry passes through the same admission path. This estimate is not a maximum
possible charge; settlement records the full actual usage, including cache
reads and writes, against the captured schedule.

The extension schedule's `effective_at` is a strict activation boundary. A
future-dated schedule fails closed in `extension_primary`; AgentFlow does not
silently fall back to another pricing authority. Exact Bedrock inference-profile
discovery also fails closed for the current paid request. Successful discovery
results are cached for 300 seconds, while failures are not cached and the next
request retries discovery. Discovery proves visibility, not `InvokeModel`
authorization; AWS still evaluates runtime invocation permission at dispatch.

### Importing an authoritative provider rate card

Use `scripts/import_provider_rate_card.py` for a provider-published or
contract-specific price schedule that has no automated first-party pricing
feed. The command validates only by default. It writes one immutable card only
when `--apply` is explicit; apply mode uses the migrated control database and
its `AGENTFLOW_INSTALLATION_ID` ownership fence. A non-null
`billing_scope_id` must already be registered for the same provider and
installation. Omit it (or set it to `null`) for a provider-global card.
Provider-global cards are selectable only when a billing scope persists the
independent `standard_list` pricing authorization. Scope ownership does not imply
that authorization: each BYO provider configuration explicitly chooses `standard_list`
or `scope_bound` when it is created. Platform scopes not explicitly listed in
`AGENTFLOW_PLATFORM_STANDARD_LIST_PRICING_PROVIDERS` use `scope_bound` pricing and
require a card with the exact `billing_scope_id`. Missing scoped
pricing blocks direct-provider dispatch. OpenRouter and xAI chat remain receipt-authoritative
and do not require a local card. xAI TTS does not return a lossless cost receipt, so a platform
xAI scope must either be explicitly authorized for the catalog's provider-global published TTS
rate or have an imported scope-bound TTS card. Set the platform authorization before a scope is
first registered; changing the allowlist later cannot reclassify that stable scope ID
and fails closed as an immutable-fact conflict.

```json
{
  "rate_card_id": "openai-public-2026-08-22",
  "billing_scope_id": null,
  "provider": "openai",
  "source": "provider-published",
  "source_version": "2026-08-22",
  "effective_from": "2026-08-22T00:00:00Z",
  "effective_until": null,
  "currency": "USD",
  "entries": [
    {
      "model": "openai/gpt-5",
      "operation": "chat_completion",
      "meter": "input_tokens",
      "unit": "token",
      "unit_size": 1000000,
      "unit_price": "1.25",
      "dimensions": {"service_tier": "standard"}
    }
  ]
}
```

Every field is exact: JSON numbers are parsed directly as decimals, decimal
strings are accepted, duplicate JSON fields and binary floats are rejected,
and prices are never inferred. `effective_until` must currently be explicit
`null`; a later card's `effective_from` ends the previous card's effective
window. Validate and then apply the same reviewed file:

```bash
uv run python scripts/import_provider_rate_card.py provider-rate-card.json
AGENTFLOW_CONTROL_DATABASE_URL=postgresql://... \
AGENTFLOW_INSTALLATION_ID=00000000-0000-0000-0000-000000000001 \
uv run python scripts/import_provider_rate_card.py provider-rate-card.json --apply
```

Each imported card is the complete effective schedule for its provider and
scope. Include every model, operation, meter, and price dimension that may be
used after `effective_from`; a newer partial card would intentionally replace
the older effective schedule and make omitted executions fail closed.

The command prints only the card identity, scope, entry count, immutable
content digest, and status. It does not fetch provider prices, route inference,
or reconcile provider statements.

`MODEL_CATALOG_LITELLM_PROJECTION_ENABLED` defaults to `true`; it projects the
resulting catalog-owned rate facts into LiteLLM's custom cost map for
compatibility consumers while AgentFlow remains the billing authority. Set it
to `false` only when a process must not mutate LiteLLM's process-global map.

## Health/Docs-Only Mode

Use this only to inspect imports, `/health`, or OpenAPI without a database.
It is not an agent runtime.

```bash
uv sync --locked
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn main:app --reload --port 8000 --log-config config/uvicorn_logging.json
```

Do not run migrations or deployment jobs in this mode. Migration commands fail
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

Application deploys are split across two repositories:

1. This repo builds and publishes the AgentFlow Docker image with
   `.github/workflows/publish-image.yml`.
2. `esconsulting-io/agentflow-infra` owns the Terraform/ECS rollout with
   `.github/workflows/terraform-deploy.yml`.
3. The infra workflow defaults to `strict-maintenance`: it stops both
   application services, runs the tenant-aware ECS migration task, and only
   then promotes the new API and worker task definitions. That task must receive
   the same `AGENTFLOW_CONTROL_DATABASE_URL` secret as the services; its
   `scripts/migrate_tenants.py` command migrates the global catalog before all
   tenant lineages. Select `compatible`
   only when every migration in the image is safe against the running revision;
   destructive migrations require `strict-maintenance`.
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

On push to `main`, `publish-image.yml` publishes the dev image and triggers the
dev `agentflow-infra` deploy with the exact image tag it just pushed. Manual
production runs of `publish-image.yml` publish the prod image and then trigger
the prod `agentflow-infra` deploy with that same image tag.

The app repo's `dev` and `prod` GitHub environments must provide
`WORKFLOW_DISPATCH_TOKEN` so the image workflow can dispatch the infra workflow.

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

Create net-new tenants through the manual `.github/workflows/provision-tenant.yml`
workflow in this repository. Select `dev` or `prod`, enter the lowercase tenant
slug, and repeat it in `confirm_tenant`. The selected GitHub environment provides
the production approval boundary and `WORKFLOW_DISPATCH_TOKEN`.

The app workflow dispatches the matching `agentflow-infra` workflow and waits for
it to finish. Infra verifies the AWS account, reuses the active AgentFlow service
network, and runs the Terraform-managed migration task with:

```text
python -m framework.database.tenant_provisioning <tenant>
```

That command creates and hardens the tenant S3 bucket, creates the PostgreSQL
database, runs Alembic migrations, and bootstraps system data. The executor
refuses to run when the migration-task image differs from the active API image,
and it does not update or restart ECS services. Tenant bootstrap therefore does
not require an Auth0 Management API client or an AgentFlow machine token; Auth0
organization setup and membership remain separate identity-plane operations.

`.github/workflows/publish-image.yml` publishes the application image; the
`agentflow-infra` repository remains the only deployment authority for ECS.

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

`scope_bound` — an imported account-specific rate card — is only ever set by an
explicit save, and only a configuration whose billing scope has such a card
imported can use it. New rows still default to `unconfigured`, which the
runtime refuses, so a configuration written without an explicit choice fails
loudly rather than guessing a rate.

Confirm the backfill left no unresolved rows before reopening traffic:

```sql
SELECT COUNT(*) AS configurations_missing_pricing_authorization
FROM llm_configurations
WHERE pricing_authorization = 'unconfigured';
```

A nonzero result before any new configuration has been saved means the backfill
did not run; do not start the new API until it reports zero.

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
| `AGENTFLOW_CONTROL_DATABASE_URL` | Every non-local deployment | API, workers, control migration | Dedicated installation-control PostgreSQL DSN for provider catalog and exact AgentFlow execution spend metadata, including single-replica standalone installations; do not point it at a tenant database. Paid provider dispatch fails closed without it outside explicit local development. |
| `AGENTFLOW_INSTALLATION_ID` | With control database | API, workers, control migration | Stable canonical non-nil UUID identifying this AgentFlow installation and owning its provider billing scopes, credential versions, rate cards, and execution charges. |
| `AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS` | For authenticated platform model-catalog enrichment | API, workers | Exact comma-separated subset of `anthropic,google,openai,openrouter,xai`. There is no default. Only listed providers have platform credentials resolved for authenticated inventory refreshes. Public LiteLLM, Bedrock pricing, models.dev, and unauthenticated OpenRouter catalog sources remain active independently. This setting does not authorize pricing. |
| `AGENTFLOW_PLATFORM_STANDARD_LIST_PRICING_PROVIDERS` | For platform direct-provider accounts billed at public list prices | API, workers | Exact comma-separated subset of `anthropic,bedrock,google,openai,xai`. There is no production default. Omitted platform providers use `scope_bound` pricing and require an imported scoped card before paid dispatch. BYO authorization is stored per provider configuration. OpenRouter and xAI chat use provider receipts, while xAI TTS requires a published-rate card. Local development may set this explicitly to use standard-list compatibility. |
| `AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE` | Optional Bedrock extension pricing rollback | API, workers | Defaults to `extension_primary`, which uses only exact models explicitly authorized by an installed extension and a `standard_list` billing scope. Set exactly `legacy_rate_card` to use the imported AWS card path for those models. Restart every API and worker process after changing it so all dispatchers use one authority. |
| `MODEL_CATALOG_REPLICA_SYNC_INTERVAL_SECONDS` | Optional | API, workers | Positive polling interval for converging every replica to the latest committed global catalog snapshot. Defaults to `30`. |
| `MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION` | Optional activation boundary | API, workers | Exact value `7` or `8`; defaults to `7`. Keep `7` until every replica reports schema-8 reader support, then activate `8` only through the separately authorized catalog rollout. Invalid values fail startup. |
| `MODEL_CATALOG_LITELLM_PROJECTION_ENABLED` | Optional | API, workers | Defaults to `true`; installs exact provider-qualified custom LiteLLM cost entries derived from the active catalog snapshot. LiteLLM remains an adapter, not the billing authority. |
| `DB_HEALTHCHECK_DATABASE` | Optional | API | Database used by `/ready` before a tenant is bound. Defaults to `postgres`; it does not exclude that database from tenant discovery. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional | API, workers | Per-tenant SQLAlchemy pool budget per process. Worst-case slots are roughly `replicas * warm tenants * DB_POOL_SIZE` held while idle, plus `replicas * bursting tenants * DB_MAX_OVERFLOW` borrowed during bursts (overflow connections close on return), plus one readiness slot per process. Defaults: `5` and `10`. Size against ~80% of the server's `max_connections`; past that, add pgbouncer rather than lowering tenant capacity. Pool env vars are strict: malformed values fail startup instead of silently falling back. |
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
| `REDIS_URL` | Budget enforcement | API | Required for monthly budget reservations and shared rate limits; also enables shared cache behavior. Compose default is `redis://redis:6379`. |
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

Capacity admission is non-blocking. A job that cannot start remains queued in PostgreSQL and is reconsidered by the
normal poll loop. Under contention, tenant names receive FIFO turns, so a tenant can start one job before rejoining
behind other waiting tenants. Rollback requires no data migration: restore the earlier worker image and review the
setting because that image interprets the same variable as a per-tenant limit.

DogStatsD reports `worker.batch.background.capacity`, `active`, `waiting_tenants`, `deferred`, `admitted`, `wait_ms`,
`lease_hold_ms`, and `active_by_tenant`. Tenant and operation tags are bounded domain dimensions; job IDs are never
used as metric tags.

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

`scripts/migrate_all_databases.sh` remains only as a wrapper around
`scripts/migrate_tenants.py`.
