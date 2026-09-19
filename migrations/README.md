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
CI also fails a pull request that changes version files under `migrations/` or
`catalog_migrations/` when that same lineage gained migrations on the base
branch after the pull request diverged. Merge or rebase onto the base branch
before merging so a newly landed migration cannot silently create a numbering
collision or a second Alembic head. The two lineages are checked independently,
and unrelated base-branch commits do not fail the check.

GitHub re-runs pull request checks only when the pull request branch is pushed,
not when the base branch moves. Re-run CI on a long-lived migration branch
before merging it, or the check reports a verdict from before the competing
migration landed.

If two PRs race and produce a new double-head, create a merge revision:

    alembic merge -m "merge heads" <rev1> <rev2>

The old `0182_llm_monthly_spend` revision is retained as a no-op compatibility
marker. That revision ID was reused for `0182_move_about_user_into_current_user`
after the monthly-spend table became unused. Tenants that already applied the
old revision can run the normal `alembic upgrade head`; do not edit
`alembic_version` by hand. Fresh databases do not create the retired table.

For a production tenant showing `0182_llm_monthly_spend`, first deploy an image
containing its compatibility revision, then run the normal tenant migration
task with that tenant selected (`TENANT=<name>
scripts/migrate_all_databases.sh`). Verify that the task reaches
`0185_merge_provider_poll_and_snapshot_heads` before promoting the application.

The deployed `0223_merge_recovery_reconciliation` revision is also retained as
a no-op compatibility marker. Its original two-parent merge became redundant
after `0222_maintenance_claim_reconciliation` was chained directly after
`0221_merge_recovery_maintenance`, but tenant databases had already recorded
the `0223` revision ID. It must remain in the graph as the linear successor to
`0222`; do not remove it or edit tenant `alembic_version` rows. An image restored
this way should resolve a tenant already at `0223` without applying schema
operations and should report the repository's current single Alembic head.

The later `0223_maintenance_workload_budget` revision reached AgentFlow dev
databases before its application feature was reverted. Its migration file and
revision ID remain immutable, and the forward
`0228_drop_maintenance_workload_budget` revision removes the obsolete column,
constraint, and partial index. Never delete `0223`, run its downgrade as an
application rollback, or edit an `alembic_version` row by hand.

Before recovering either compatibility case, verify that `alembic_version`
contains exactly one row. Multiple rows can be valid residue from an interrupted
historical multi-head migration, but must be investigated against the graph that
created them; do not collapse, stamp, or update those rows manually. If the
single marker is any other unknown revision, stop and inspect the database
history instead of modifying `alembic_version`.

The deployed `0214_agent_run_conversation_origin` revision is retained as a
no-op compatibility marker for tenant databases from the former agent-run
migration line. It rejoins the current accounting chain at
`0216_daily_usage_reporting`, so those databases replay the missing
`0215_attempt_price_snapshots` migration before continuing normally. Do not
remove the marker or stamp over it manually.

## Reviewing a migration

Before merging a migration PR:

- Downgrade path exists and is tested locally.
- No `op.execute()` statements that assume tenant-specific data shapes
  (migrations run against every tenant).
- Indexes on new columns are added in the same revision when the column
  is queried (don't leave that to a follow-up).
- Column additions with `NOT NULL` include a server default or a backfill
  step — tenants with existing data can't insert without one.

## Safe autogenerate and schema ownership

Run the read-only drift gate before using autogenerate:

    export DATABASE_URL=postgresql+psycopg://...
    uv run --locked python scripts/check_alembic_autogenerate.py

The command compares the configured PostgreSQL catalog to
`framework/database/migration_models.py`, verifies the current Alembic head,
checks registered migration/PostgreSQL-owned objects, and exits non-zero for
any unsafe or unexpected diff. `DATABASE_URL` must be set explicitly; the gate
will not fall back to the example URL in `alembic.ini`. It starts a read-only
transaction, compares rendered defaults without executing default expressions,
and never creates or applies a migration. Ownership declarations live in
`migrations/schema_contract.py`.

Model metadata wins whenever it declares an object. The ownership registry is
only consulted for reflected objects with no model counterpart, so adding a
complete ORM mapping transfers comparison to Alembic without a second switch.
Unregistered reflected-only removals remain visible and block autogenerated
revision creation. Registered tables/columns without metadata coverage are
reported as parity gaps by the read-only gate: the registry prevents unsafe
DDL, but it does not claim full drift coverage until a mapping exists.

Generated columns are the narrow exception. Alembic invokes a custom
server-default comparator before its computed-column comparator and cannot
render a reflected `Computed` object for that hook. Registered generated
columns are therefore excluded from Alembic's default comparison, while the
read-only gate requires their declarative columns to remain computed and
compares their exact `pg_get_expr` catalog definitions to migration history.

Autogenerated output is only a draft and must be reviewed manually. Never
trust it to preserve these contracts without checking the migration and the
PostgreSQL definition directly:

- JSONB defaults and object/array shape.
- Partial, expression, covering, concurrent, GIN, and HNSW indexes.
- Vector dimensions and operator classes.
- Enum-like `CHECK` constraints and their allowed values.
- Tenant data backfills, rewrites, or destructive data operations.

Intentional destructive DDL must be hand-authored after review. The Alembic
environment refuses to write an autogenerated revision containing removals,
type changes, stricter nullability, or an existing server-default change.
