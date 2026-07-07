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

## Infra Predeploy Diagnostics

This repo publishes images and dispatches deploys, but the ECS predeploy task
runner is owned by the infra workflow. If that workflow starts a predeploy task,
it should report the task ARN, last status, stopped reason, exit code, and log
stream or log group on failure, and it should stop any still-running predeploy
task on timeout or cancellation.
