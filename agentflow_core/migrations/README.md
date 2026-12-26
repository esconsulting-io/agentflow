# Alembic Migrations

Schema migrations for the tenant Postgres schema. Each tenant runs the same set
of migrations against its own database; there is no cross-tenant migration
coordination.

## Applying migrations

Local:

    make db-migrate

All tenants (CI / deploy):

    uv run python agentflow_core/scripts/migrate_tenants.py

To check the current head(s):

    alembic heads

## Ordering convention

Migrations are numbered sequentially starting at `0001_baseline_schema.py`.
Each revision has exactly one parent, so `alembic heads` should return a
single head in normal operation.

Create a revision with `make db-new-migration MSG="..."`. It numbers the new
revision after the single head and names the file after the revision id
(`NNNN_<slug>.py`).

Revisions above `0453` are linted by the MIG-2 to MIG-5 rules in
`rules/mig_migration_lint.py` (`make rules`, CI and pre-commit): file name equals the revision id, one string `down_revision`,
a `downgrade()` that inverts the revision or raises
`IrreversibleMigration(reason)` (`migrations/irreversible.py`), indexes on
existing tables built with `migrations/online_index_v1.py`, no
`lock_timeout`/`statement_timeout` settings, no `framework`/`app`/`config`/
`tools` imports, and no single-statement `UPDATE`/`DELETE` of a hot table
(`HOT_TABLES` in `rules/mig_migration_lint.py`: the per-request ledgers, the
per-turn conversation tables, the job journals, KB content and inbound
receipts) unless the statement goes through `backfill_v1.run_batched`.
A justified exception names one of the cases the rule declares, on the reported
line or a comment line above it: `# allow[MIG-4/online-index:empty-table]: <reason>`
or `# allow[MIG-5/hot-table:bounded-rows]: <reason>` (`make rules-explain ID=MIG-4`
lists them). The old `# migration-lint: allow <RULE> <reason>` pragma names no
case, so it now fails. `irreversible.py`, `online_index_v1.py` and `backfill_v1.py`
are imported by revisions, so they are append-only: a change ships as a new `_v2`
module.

`model_retirement.py` is frozen for pre-0480 history: it reads
`llm_configurations.deleted_at`, which `0480_drop_legacy_lifecycle_columns`
replaced with `archived_at`. New retirement revisions use
`model_retirement_v2.py` (same API); MIG-5/retired-helper fails any revision
after 0480 in the chain that imports the frozen module.

### Rewriting data in a hot table

Split the change into two revisions. The first holds the DDL only (a nullable
column, a new table, an index built `CONCURRENTLY`) and commits in seconds. The
second rewrites the rows with `backfill_v1.run_batched(name, statement,
start_after=...)`: the statement selects at most `:batch_size` keys after
`:after` in key order, rewrites them and returns their keys, and its predicate
skips rows it already rewrote. Each batch commits on its own inside an
autocommit block, so a timeout or crash keeps the finished batches and a rerun
continues from there; progress is logged as it goes. Pass the statement string
directly to `run_batched` so the lint can see it is batched. When the rewrite
would still take too long for a deploy, make it a post-deploy job instead.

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
CI also fails a pull request that changes version files under `migrations/`
when the base branch gained migrations there after the pull request diverged.
Merge or rebase onto the base branch before merging so a newly landed migration
cannot silently create a numbering collision or a second Alembic head.
Unrelated base-branch commits do not fail the check.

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
uv run python agentflow_core/scripts/migrate_tenants.py`). Verify that the task reaches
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

## Immutable history (`versions.lock`)

`migrations/versions.lock` holds a sha256 for every revision file, every `migrations/*.py` helper a revision
imports (transitively), and the files `reconciled_history_manifest.json` pins. The `MIG-2/immutable-history` rule
(`make rules`, run by CI lint and pre-commit) fails when the tree no longer matches the lock. After adding a revision, record it:

```bash
uv run python scripts/check_migration_lock.py --update
```

`--update` refreshes an entry only while its file is not yet on `origin/main`, so a revision can still change inside
its own PR. Editing or deleting merged history is refused; if it is truly unavoidable, rerun with
`--allow-history-change`, label the PR `migration-history-change`, and get a review from the `migrations/`
CODEOWNERS. The **Migration history lock** workflow enforces the label against the base branch's lock.

## Backward compatibility and expand/contract

Every revision declares a module-level `backward_compatible` boolean, and
`tests/unit/framework/test_alembic_revision_graph.py` fails for any revision that
does not. New revisions start at `None` from the template, so the author must
choose.

`backward_compatible = True` promises that the previous release's code keeps
working against the upgraded schema. A zero-downtime deploy reads the flag of every
revision pending for every tenant (`framework.extensions.migrations.pending_revisions`)
and, when all of them are `True`, migrates while the previous release keeps
serving and then rolls the new release in. Any pending `False` revision keeps
the maintenance hold: services stop, every tenant migrates, then the new release
starts.

Declare `True` only for expand changes:

- `CREATE TABLE`, new indexes that are not unique.
- New columns that are nullable or carry a server default.
- Data backfills that old code neither reads differently nor writes over.

Declare `False` for contract or tightening changes:

- Renaming or dropping a table, column, index the code names, or constraint.
- Changing a column type or JSON shape the previous code reads or writes.
- `NOT NULL` without a server default, new unique, check, or foreign-key
  constraints the previous code could violate.
- Rewriting or deleting rows the previous code depends on.

Ship a rename or drop as expand/contract across releases so each release stays
`True`:

1. Expand: add the new column or table (`True`) and release code that writes
   both shapes and reads the new one, backfilling old rows.
2. Contract: in a later release, once the expand release is deployed and no
   longer maps, reads, or writes the old column or table, drop it. Because the
   previous release no longer touches the dropped object, the contract revision
   declares `True`. Shipping it in the same release that stops using the object
   makes it `False`.

When unsure, declare `False`: the cost is minutes of maintenance downtime, while
a wrong `True` breaks the serving release mid-deploy.

### What CI enforces (MIG-6)

Two blocking rules in `rules/mig_6_stable_contract.py` read every revision a
branch adds (merged history is exempt):

- **MIG-6/drop-before-stable.** A revision may not drop or rename away a table
  or column that the latest stable release still maps. The latest stable
  release is the newest `vX.Y.Z` tag with no `rc` or `dev` suffix. "Maps" means
  that tag's ORM models or its `migrations/schema_contract.py` list the object.
  The rule reads the tag's files with `git show <tag>:<path>`. A clone without
  the tag fetches it, and a drop the rule cannot resolve fails rather than
  passing. Revision 0480 (#3276) would have failed: it dropped six columns that
  v0.8.0 still mapped. A revision that declares `compatible_after` is checked
  against the commit that added the named revision instead, and the deploy
  plan enforces the rest per database (see "How to drop a column").
- **MIG-6/incompatible-reason.** A revision that declares
  `backward_compatible = False` also declares a module-level
  `incompatible_reason` saying why expand/contract is not possible here (for
  example, a data repair that cannot be made compatible) and who approved it:

  ```python
  backward_compatible = False
  incompatible_reason = "Repairs rows the previous release corrupts on every write; approved by <name>"
  ```

### How to drop a column

1. **Stop using the column.** Remove it from the ORM model in
   `framework/database/migration_models.py` (and from
   `migrations/schema_contract.py` if it is registered there), and stop every
   read and write of it. Merge that change.
2. **Drop the column, naming where it stopped mattering.** Add a revision that
   drops it, with `backward_compatible = True` and
   `compatible_after = "<revision id>"`: any revision merged after step 1.
   MIG-6/drop-before-stable checks the drop against the code at the commit
   that added that revision. There is no waiting for a release: the drop can
   merge as soon as step 1 has merged and some revision has landed after it.
3. **Each database decides at deploy.** `pending_revisions` reports the drop as
   backward compatible only on a database that had already applied the named
   revision. Such a database was last served by code that no longer names the
   column, so the drop runs rolling. A database still behind it (for example a
   self-hoster upgrading straight from an older stable release) is served by
   code that still names the column. There the plan reports `False`, and that
   deploy runs in strict maintenance. The release rehearsal reads the same plan,
   so a release candidate that carries such a jump is marked migration-risky.

Without `compatible_after`, MIG-6 checks the drop against the latest stable
`vX.Y.Z` tag instead (release candidates do not count), so the drop merges only
once a stable release has shipped step 1.

Dropping a table works the same way: unmap the model and merge that, then drop
it with `compatible_after`.

## Reviewing a migration

Before merging a migration PR:

- `downgrade()` is a real inverse tested locally with `make db-downgrade`, or raises
  `IrreversibleMigration(reason)`. It serves development and tests only: deployed databases never downgrade
  (`docs/compatibility.md`).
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
