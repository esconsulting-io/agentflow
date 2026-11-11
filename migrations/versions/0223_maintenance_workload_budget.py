"""Per-tenant maintenance workload cap and the index its spend basis reads.

This follows the deployed-revision recovery migration now at the tip of main.
"""

from __future__ import annotations

import re

from alembic import op
import sqlalchemy as sa

revision = "0223_maintenance_workload_budget"
down_revision = "0223_merge_recovery_reconciliation"
branch_labels = None
depends_on = None
backward_compatible = False

_WORKLOAD_INDEX = "llm_usage_events_named_workload_month_idx"
_WORKLOAD_INDEX_KEYS = ("tenant_name", "agent_name", "created_at")
_WORKLOAD_INDEX_PREDICATE = "agent_name IS NOT NULL AND agent_id IS NULL"
# pg_index.indoption is a per-key bitmask; DESC implies NULLS FIRST, which is how
# PostgreSQL stores the created_at key of this index.
_INDEX_OPTION_DESC = 1
_INDEX_OPTION_NULLS_FIRST = 2
_WORKLOAD_INDEX_KEY_OPTIONS = (0, 0, _INDEX_OPTION_DESC | _INDEX_OPTION_NULLS_FIRST)


def _normalize_index_expression(value: str) -> str:
    return re.sub(r'[\s()"]+', "", value.lower()).replace("::text", "")


def _workload_index_state() -> dict[str, object] | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT
                    table_relation.relname AS table_name,
                    access_method.amname AS access_method,
                    index_metadata.indisvalid AS is_valid,
                    index_metadata.indisready AS is_ready,
                    index_metadata.indisunique AS is_unique,
                    index_metadata.indnkeyatts AS key_attribute_count,
                    index_metadata.indnatts AS attribute_count,
                    index_metadata.indoption::text AS key_options,
                    pg_get_indexdef(index_metadata.indexrelid, 1, true) AS first_key_definition,
                    pg_get_indexdef(index_metadata.indexrelid, 2, true) AS second_key_definition,
                    pg_get_indexdef(index_metadata.indexrelid, 3, true) AS third_key_definition,
                    pg_get_expr(
                        index_metadata.indpred,
                        index_metadata.indrelid,
                        true
                    ) AS predicate_definition
                FROM pg_index AS index_metadata
                JOIN pg_class AS index_relation
                  ON index_relation.oid = index_metadata.indexrelid
                JOIN pg_namespace AS index_namespace
                  ON index_namespace.oid = index_relation.relnamespace
                JOIN pg_class AS table_relation
                  ON table_relation.oid = index_metadata.indrelid
                JOIN pg_am AS access_method
                  ON access_method.oid = index_relation.relam
                WHERE index_namespace.nspname = current_schema()
                  AND index_relation.relname = :index_name
                """
            ),
            {"index_name": _WORKLOAD_INDEX},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _key_options(index_state: dict[str, object]) -> tuple[int, ...]:
    return tuple(int(option) for option in str(index_state["key_options"]).split())


def _is_exact_workload_index(index_state: dict[str, object]) -> bool:
    # A per-column pg_get_indexdef(oid, n, ...) renders only the key itself: it omits
    # ASC/DESC and NULLS ordering at both pretty settings, so a DESC key is indistinguishable
    # from an ASC one there. Ordering is therefore compared through pg_index.indoption, and
    # the key definitions are compared as bare columns.
    expected_keys = tuple(_normalize_index_expression(value) for value in _WORKLOAD_INDEX_KEYS)
    actual_keys = tuple(
        _normalize_index_expression(str(index_state[field_name]))
        for field_name in ("first_key_definition", "second_key_definition", "third_key_definition")
    )
    return (
        index_state["table_name"] == "llm_usage_events"
        and index_state["access_method"] == "btree"
        and index_state["is_valid"] is True
        and index_state["is_ready"] is True
        and index_state["is_unique"] is False
        and index_state["key_attribute_count"] == 3
        and index_state["attribute_count"] == 3
        and actual_keys == expected_keys
        and _key_options(index_state) == _WORKLOAD_INDEX_KEY_OPTIONS
        and _normalize_index_expression(str(index_state["predicate_definition"]))
        == _normalize_index_expression(_WORKLOAD_INDEX_PREDICATE)
    )


def _ensure_named_workload_month_index() -> None:
    index_state = _workload_index_state()
    if index_state is not None and _is_exact_workload_index(index_state):
        return
    if index_state is not None:
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_WORKLOAD_INDEX}"))
    op.execute(
        sa.text(
            f"""
            CREATE INDEX CONCURRENTLY {_WORKLOAD_INDEX}
            ON llm_usage_events (tenant_name, agent_name, created_at DESC)
            WHERE {_WORKLOAD_INDEX_PREDICATE}
            """
        )
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    # NULL means "inherit the deployment default"; the accessor, not the column,
    # owns that fallback. 0 is a distinct, meaningful value: maintenance stopped.
    #
    # Both statements are idempotent because the autocommit block below commits this
    # half before the index build starts, while the 0223 version stamp is only written
    # once upgrade() returns. A failed build therefore leaves committed columns behind
    # an unstamped revision, and the retry has to be able to re-run this.
    op.execute("""
        ALTER TABLE tenant_config
            ADD COLUMN IF NOT EXISTS maintenance_monthly_budget_usd NUMERIC(10, 2);
    """)
    # PostgreSQL has no ADD CONSTRAINT IF NOT EXISTS, so probe pg_constraint first.
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'tenant_config_maintenance_budget_check'
                  AND conrelid = 'tenant_config'::regclass
            ) THEN
                ALTER TABLE tenant_config
                    ADD CONSTRAINT tenant_config_maintenance_budget_check
                        CHECK (maintenance_monthly_budget_usd IS NULL OR maintenance_monthly_budget_usd >= 0);
            END IF;
        END $$;
    """)
    # The maintenance admission gate sums one tenant's month of workload-attributed
    # ledger rows before each maintenance operation. Without this the gate degrades
    # into a month-wide scan of llm_usage_events on a background path that runs per
    # settled conversation.
    #
    # The predicate mirrors the gate's own WHERE clause exactly: platform attribution
    # stamps a reserved name and clears the agent id, so (agent_name IS NOT NULL AND
    # agent_id IS NULL) is the whole readable set and nothing else is indexed. Partial
    # on agent_name alone would index the id-attributed agent-run majority -- entries
    # this index's only reader can never return -- and would leave the one case that
    # motivates the id predicate unbounded: a tenant whose own agent is named
    # "Maintenance" would have that agent's entire month of chat rows scanned and then
    # discarded on the heap, which is the month-wide scan this index exists to prevent.
    #
    # env.py wraps every revision in a single transaction, and PostgreSQL rejects
    # CREATE INDEX CONCURRENTLY inside a transaction block (SQLSTATE 25001), so the
    # concurrent DDL runs in an autocommit block. The SET LOCAL guards above are
    # transaction-scoped and deliberately do not apply to it: a concurrent build
    # takes no blocking lock and must not be cut short by statement_timeout.
    #
    # The build is guarded by a catalog probe rather than CREATE ... IF NOT EXISTS. A
    # concurrent build that fails partway leaves an INVALID index holding the name, and
    # IF NOT EXISTS matches on name only: it would skip the rebuild, the retry would
    # stamp 0223 over a dead index the planner cannot use, and the gate would silently
    # fall back to the month-wide scan this index exists to prevent.
    with op.get_context().autocommit_block():
        _ensure_named_workload_month_index()


def downgrade() -> None:
    # DROP INDEX CONCURRENTLY carries the same in-transaction restriction as the
    # CREATE above, so it gets its own autocommit block; the ALTER TABLE below then
    # runs transactionally in the revision's own transaction.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_named_workload_month_idx")
    op.execute("""
        ALTER TABLE tenant_config
            DROP CONSTRAINT IF EXISTS tenant_config_maintenance_budget_check,
            DROP COLUMN IF EXISTS maintenance_monthly_budget_usd;
    """)
