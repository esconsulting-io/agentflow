"""Drop the 20 tables CQ-011 retired, or move them to the ``retired`` schema where the 0195 budget runtime left data.

Nothing reads or writes these tables any more. They are the dormant 0195 provider-extensible budget schema, its
rollups, and one-time migration bookkeeping from 0158, 0212, 0231 and 0252. The three financial-evidence archives
(``legacy_usage_outbox_archive``, ``legacy_estimate_conflict_archive``, ``rejected_admission_usage_archive``) are
kept on purpose (decision 2026-12-08) and are not touched here; see ``RETAINED_EVIDENCE_TABLES``.

The 20 tables fall in two groups:

* ``BUDGET_RUNTIME_TABLES`` would only hold rows if the 0195 budget runtime ever ran in this database. On dev-next
  (12 tenants, checked 2026-12-09 for ES-1024) every one of them is empty.
* The other 11 hold migration state whose content is fixed by the migrations that wrote it: singleton state
  rows, seeded subjects and lineages, guardrail downgrade markers, the 0195 change-capture queue (pointers into
  ``llm_usage_events`` and ``persistence_outbox``, which keep their rows), and the 0231 attempt cutoff (its attempt ids
  were copied into ``budget_opening_attempts`` by 0388; ``provider_attempt_evidence`` keeps the rows it copied).

Each database decides on its own, so no deployment loses rows nobody has looked at: when every runtime table is
empty, all 20 are dropped. When any runtime table has rows, nothing is dropped; all 20 move to the ``retired``
schema (partitions included) and a NOTICE names the tables that had rows. The runtime tables reference the
bookkeeping ones by foreign key, which is why the decision covers the whole set rather than one table at a time.
Moving a table back is ``ALTER TABLE retired.<name> SET SCHEMA public``.

Contract step of an expand/contract. #3024 and #3156 stopped mapping and reading these tables; 0468 is the first
revision merged after them. A database that had applied 0468 is served by code that no longer names the tables, so
this runs while it serves. A database still behind 0468 plans this revision as strict maintenance
(``compatible_after``, MIG-6).
"""

from alembic import op

from migrations.irreversible import IrreversibleMigration

revision = "0505_drop_retired_tables"
down_revision = "0504_agent_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True
compatible_after = "0468_paired_lifecycle_archived_at"

RETIRED_SCHEMA = "retired"

# Rows here mean the 0195 budget runtime ran in this database. Children before parents.
BUDGET_RUNTIME_TABLES = (
    "budget_counter_events",
    "budget_operation_counters",
    "budget_capacity_grants",
    "usage_daily_rollups",
    "budget_operations",
    "budget_monthly_balances",
    "budget_dimension_set_members",
    "usage_rollup_events",
    "budget_dimension_sets",
)
# All 20, in drop order: the runtime tables above, then migration bookkeeping (parents of the runtime tables last).
# Written out in full so MIG-6 can read every dropped name.
RETIRED_TABLES = (
    "budget_counter_events",
    "budget_operation_counters",
    "budget_capacity_grants",
    "usage_daily_rollups",
    "budget_operations",
    "budget_monthly_balances",
    "budget_dimension_set_members",
    "usage_rollup_events",
    "budget_dimension_sets",
    "legacy_attempt_cutoff",
    "budget_reporting_lineage_members",
    "system_catalog_state",
    "guardrail_runtime_catalog_backfill",
    "guardrail_assignment_runtime_backfill",
    "budget_subjects",
    "budget_schema_state",
    "budget_reporting_lineages",
    "budget_redis_state",
    "budget_projection_cursors",
    "budget_legacy_capture",
)
# 0195 helpers whose bodies name only the tables above; neither is attached to a trigger or called by code.
RETIRED_FUNCTIONS = ("ensure_budget_period_partitions(date)", "capture_legacy_budget_write()")


def _runtime_rows_sql() -> str:
    """Names the runtime tables that have rows, as a comma-separated list, in ``runtime_with_rows``."""
    return "\n".join(
        f"""
            IF to_regclass('{table}') IS NOT NULL AND EXISTS (SELECT FROM {table}) THEN
                runtime_with_rows := array_append(runtime_with_rows, '{table}');
            END IF;"""
        for table in BUDGET_RUNTIME_TABLES
    )


def _retire_sql() -> str:
    """Moves every retired table, and each of its partitions, to the retired schema."""
    return "\n".join(
        f"""
            IF to_regclass('{table}') IS NOT NULL THEN
                FOR part IN
                    SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                    WHERE i.inhparent = '{table}'::regclass
                LOOP
                    EXECUTE format('ALTER TABLE %I SET SCHEMA {RETIRED_SCHEMA}', part);
                END LOOP;
                ALTER TABLE {table} SET SCHEMA {RETIRED_SCHEMA};
            END IF;"""
        for table in RETIRED_TABLES
    )


def upgrade() -> None:
    # A plpgsql body is not a catalog dependency: DROP TABLE would succeed and the function would fail later.
    op.execute(f"""
        DO $$
        DECLARE readers text;
        BEGIN
            SELECT string_agg(p.oid::regprocedure::text, ', ') INTO readers
            FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = current_schema()
              AND p.oid::regprocedure::text NOT IN ({", ".join(f"'{f}'" for f in RETIRED_FUNCTIONS)})
              AND p.prosrc ~ '\\m({"|".join(RETIRED_TABLES)})\\M';
            IF readers IS NOT NULL THEN
                RAISE EXCEPTION 'Retired tables are still named by database functions: %', readers;
            END IF;
        END $$
    """)
    # The ledger keeps its nullable budget_operation_id column; only the reference to the dead table goes.
    op.execute("ALTER TABLE llm_usage_events DROP CONSTRAINT IF EXISTS llm_usage_events_budget_operation_fkey")
    for function in RETIRED_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {function}")
    # Where the budget runtime left rows, keep everything: move all 20 out of the search path first.
    op.execute(f"""
        DO $$
        DECLARE
            runtime_with_rows text[] := ARRAY[]::text[];
            part text;
        BEGIN
            {_runtime_rows_sql()}
            IF cardinality(runtime_with_rows) > 0 THEN
                CREATE SCHEMA IF NOT EXISTS {RETIRED_SCHEMA};
                {_retire_sql()}
                RAISE NOTICE 'CQ-011: budget runtime tables have rows (%); moved the 20 retired tables to schema % '
                    'instead of dropping them', array_to_string(runtime_with_rows, ', '), '{RETIRED_SCHEMA}';
            END IF;
        END $$
    """)
    # Drops whatever is still in the search path, which is nothing where the block above moved the tables.
    # No CASCADE: an unexpected dependent view or foreign key stops the migration instead of vanishing.
    # Partitioned parents drop their monthly partitions with them.
    for table in RETIRED_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")


def downgrade() -> None:
    raise IrreversibleMigration(
        "where the tables were dropped they held only retired state; recreating them empty would misrepresent history. "
        f"Where they were kept, they are in the {RETIRED_SCHEMA} schema: move them back with "
        f"ALTER TABLE {RETIRED_SCHEMA}.<name> SET SCHEMA public. Otherwise restore from backup."
    )
