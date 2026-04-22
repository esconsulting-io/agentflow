# Alembic Migrations

Schema migrations for the tenant Postgres schema. Each tenant runs the same set
of migrations against its own database; there is no cross-tenant migration
coordination.

## Applying migrations

Local:

    make db-migrate

All tenants (CI / deploy):

    scripts/migrate_all_databases.sh

To check the current head(s):

    alembic heads

## Ordering convention

Migrations are numbered sequentially starting at `0001_baseline_schema.py`.
Each revision has exactly one parent, so `alembic heads` should return a
single head in normal operation.

## Multi-head resolution

Two migrations both start with `0018_`:

- `0018_kb_documents_uploaded_by.py`
- `0018_prompt_configs.py`

This happened because two feature branches landed the same migration slot
concurrently. The resulting two-head state is resolved by `0019_merge_0018_heads.py`,
an Alembic merge revision with no schema operations — its only purpose is to
collapse the branches back to a single linear history.

If you add a migration, take the next available integer based on
`alembic heads` (not based on file listing) to avoid repeating this merge.
If two PRs race and produce a new double-head, create a merge revision:

    alembic merge -m "merge heads" <rev1> <rev2>

## Reviewing a migration

Before merging a migration PR:

- Downgrade path exists and is tested locally.
- No `op.execute()` statements that assume tenant-specific data shapes
  (migrations run against every tenant).
- Indexes on new columns are added in the same revision when the column
  is queried (don't leave that to a follow-up).
- Column additions with `NOT NULL` include a server default or a backfill
  step — tenants with existing data can't insert without one.
