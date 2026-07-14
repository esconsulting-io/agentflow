# System KB Operations

System KB work has two separate operational phases.

## Deploy-Safe Catalog Sync

Deploy migration paths should run:

```bash
uv run python scripts/migrate_tenants.py
```

Per tenant, this runs Alembic, then `scripts/db_migrate.py`, then
`scripts/sync_system_catalog.py`. This phase is limited to schema migration,
tenant database creation/discovery, deterministic system catalog convergence,
and bounded database readiness checks. It upserts system KB rows and agent
assignments, but it must not crawl websites, read KB source files, initialize
embedding providers, rebuild cache fingerprints, or write vectors.

## Explicit Source Reindexing

System KB source indexing is an operational job:

```bash
uv run python scripts/reindex_system_kbs.py
```

Use `--tenant <name>` to target specific tenants, `--force-rebuild` to bypass
cache validation, and `--continue-on-error` to keep processing later tenants
after a failure. Manual workflow tenant input and the
`SYSTEM_KB_REINDEX_TENANTS` repo variable accept letters, digits, underscores,
and hyphens separated by commas or spaces; letters are normalized lowercase to
match Python tenant validation. Any tenant or source failure still exits
non-zero so scheduled runs surface partial failures. The
`System KB Reindex` workflow exposes the same operation for manual or scheduled
runs.

Provider credentials such as Bedrock, OpenAI, or Cohere belong to this reindex
job. Migration success does not validate model-provider access.

## KB-009 Icon Migration Audit

Before declaring migration `0128_canonical_ui_icon_keys` covered in every
active tenant, run the read-only operational audit:

```bash
uv run python scripts/audit_kb_icon_migration.py
```

Tenant selection uses the same precedence as `scripts/migrate_tenants.py`:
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
