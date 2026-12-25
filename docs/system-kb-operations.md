# System KB Operations

System KB work has two separate operational phases.

## Deploy-Safe Catalog Sync

Deploy migration paths should run:

```bash
uv run python agentflow_core/scripts/migrate_tenants.py
```

Per tenant, this runs Alembic, then `agentflow_core/scripts/db_migrate.py`, then
`agentflow_core/scripts/sync_system_catalog.py`. This phase is limited to schema migration,
tenant database creation/discovery, deterministic system catalog convergence,
and bounded database readiness checks. It upserts system KB rows and agent
assignments, but it must not crawl websites, read KB source files, initialize
embedding providers, rebuild cache fingerprints, or write vectors.

## Source Reindexing

System KB source indexing is a tenant-aware scheduled worker job. The built-in
`system_kb_reindex` job runs at `0 6 * * 0` in UTC, records each occurrence in
`scheduled_job_executions`, and enqueues the effectful work onto the durable
batch worker. The batch job uses the application's tenant database, provider
credentials, processing lease, and runtime catalog. Tenant bootstrap seeds the
schedule idempotently; existing operator edits to its active state, schedule,
timezone, and config remain authoritative.

Set `config_json.force_rebuild` to a JSON boolean to bypass cache validation for
scheduled executions. The scheduled handler returns after enqueueing, so a
long crawl does not block that tenant's scheduler poll or consume scheduled-job
worker capacity. At most one active reindex batch job is allowed per tenant,
and each worker process runs only one system-KB reindex across tenants at a
time. The batch job has a two-hour execution timeout, renews its durable lease,
and processes sources sequentially. A failed source fails the batch job while
preserving the prior published website index. If a worker dies after claiming
the job, stale recovery fails that attempt instead of replaying potentially
effectful crawl and embedding work; the next scheduled occurrence or an
explicit operator run performs the next attempt.

For an operator-initiated reindex, the CLI remains available:

```bash
uv run python agentflow_core/scripts/reindex_system_kbs.py
```

Use `--tenant <name>` to target specific tenants, `--force-rebuild` to bypass
cache validation, and `--continue-on-error` to keep processing later tenants
after a failure. Any tenant or source failure still exits non-zero. This path is
for explicit operator use; periodic execution belongs to the application worker
and does not require direct database or provider credentials in GitHub Actions.

Provider credentials such as Bedrock, OpenAI, or Cohere belong to this reindex
job. Migration success does not validate model-provider access.

Before rolling back to an application version without this batch operation,
set the `system_kb_reindex` schedule inactive and let any queued or processing
`system_kb_reindex` batch job finish or cancel it while the current worker code
is still running. The rollback leaves the converged schedule row in each tenant
database. Older scheduled-job workers only claim registered job types, so that
row remains dormant and its next run is not advanced. No schema or data
rollback is required; reactivating the row after redeploy resumes the schedule.

## KB-009 Icon Migration Audit

Before declaring migration `0128_canonical_ui_icon_keys` covered in every
active tenant, run the read-only operational audit:

```bash
uv run python agentflow_core/scripts/audit_kb_icon_migration.py
```

Tenant selection uses the same precedence as `agentflow_core/scripts/migrate_tenants.py`:
`TENANT`, then `TENANT_NAMES`/`TENANT_DATABASES`, then PostgreSQL database
discovery. Run without those overrides to audit all active tenant databases;
use `TENANT=acme` or an explicit tenant list for a scoped check.

The command opens each tenant connection with PostgreSQL
`default_transaction_read_only=on` and issues only `SELECT` statements. It
checks that the applied Alembic revision is `0128` or a descendant of it, and
reports every non-canonical value in `knowledge_bases.config.icon` without
repairing or normalizing any row.

Stdout is one JSON report. `ok: true` and exit code `0` mean every resolved
tenant was reachable, migration `0128` is covered, and no unsupported icon
values were found. Missing tenant discovery, connection/schema errors,
uncovered migration revisions, and unsupported persisted values produce
`ok: false` and exit code `1`; the `issues` array identifies the tenant and
check. This audit is diagnostic only and never mutates tenant data.

## Infra Predeploy Diagnostics

This repo publishes images and dispatches deploys, but the ECS predeploy task
runner is owned by the infra workflow. If that workflow starts a predeploy task,
it should report the task ARN, last status, stopped reason, exit code, and log
stream or log group on failure, and it should stop any still-running predeploy
task on timeout or cancellation.
