"""Preserve provider-reported costs without imposing a fixed decimal scale."""

from __future__ import annotations

import re

from alembic import op
import sqlalchemy as sa

revision = "0211_exact_provider_cost_precision"
down_revision = "0210_snapshot_capture_reason"
branch_labels = None
depends_on = None
backward_compatible = False

_EXACT_COST_TYPE = sa.Numeric()
_PROVIDER_BATCH_INDEX = "uq_batch_jobs_provider_batch_identity"
_PROVIDER_BATCH_INDEX_KEYS = (
    "metadata->'provider_batch'->>'provider'",
    "metadata->'provider_batch'->>'provider_batch_id'",
)
_PROVIDER_BATCH_INDEX_PREDICATE = (
    "metadata->'provider_batch'->>'provider' IS NOT NULL "
    "AND metadata->'provider_batch'->>'provider_batch_id' IS NOT NULL"
)

_NARROWED_COST_COLUMNS = (
    ("llm_usage_events", "input_cost_usd", 14, 8),
    ("llm_usage_events", "output_cost_usd", 14, 8),
    ("llm_usage_events", "cached_cost_usd", 14, 8),
    ("llm_usage_events", "cache_write_cost_usd", 14, 8),
    ("llm_usage_events", "total_cost_usd", 14, 8),
    ("persistence_outbox", "usage_total_cost_usd", 14, 8),
    ("conversations", "total_cost_usd", 20, 8),
    ("budget_monthly_balances", "committed_cost_usd", 20, 8),
    ("budget_operations", "actual_cost_usd", 20, 8),
    ("budget_operation_counters", "actual_cost_usd", 20, 8),
    ("budget_counter_events", "actual_cost_usd", 20, 8),
    ("usage_daily_rollups", "total_cost_usd", 20, 8),
    ("usage_daily_rollups", "embedding_cost_usd", 20, 8),
    # The month-spend counter (0208) is fed by an AFTER INSERT trigger that
    # writes ``NEW.total_cost_usd`` straight from ``llm_usage_events``. Leaving
    # the counter at NUMERIC(20, 8) while the ledger becomes unconstrained would
    # let Postgres silently round every cost carrying more than 8 decimal places
    # on the way into the counter — the ledger and the counter would disagree
    # for exactly the exact-cost rows this migration exists to preserve, and
    # nothing would raise. The trigger body does no casting of its own, so
    # widening the column is the whole fix.
    ("tenant_month_spend", "total_cost_usd", 20, 8),
)


def _normalize_index_expression(value: str) -> str:
    return re.sub(r'[\s()"]+', "", value.lower()).replace("::text", "")


def _provider_batch_index_state() -> dict[str, object] | None:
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
                    index_metadata.indnullsnotdistinct AS nulls_not_distinct,
                    index_metadata.indnkeyatts AS key_attribute_count,
                    index_metadata.indnatts AS attribute_count,
                    pg_get_indexdef(index_metadata.indexrelid, 1, true) AS first_key_definition,
                    pg_get_indexdef(index_metadata.indexrelid, 2, true) AS second_key_definition,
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
            {"index_name": _PROVIDER_BATCH_INDEX},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _is_exact_provider_batch_index(index_state: dict[str, object]) -> bool:
    expected_keys = tuple(_normalize_index_expression(value) for value in _PROVIDER_BATCH_INDEX_KEYS)
    actual_keys = tuple(
        _normalize_index_expression(str(index_state[field_name]))
        for field_name in ("first_key_definition", "second_key_definition")
    )
    return (
        index_state["table_name"] == "batch_jobs"
        and index_state["access_method"] == "btree"
        and index_state["is_valid"] is True
        and index_state["is_ready"] is True
        and index_state["is_unique"] is True
        and index_state["nulls_not_distinct"] is False
        and index_state["key_attribute_count"] == 2
        and index_state["attribute_count"] == 2
        and actual_keys == expected_keys
        and _normalize_index_expression(str(index_state["predicate_definition"]))
        == _normalize_index_expression(_PROVIDER_BATCH_INDEX_PREDICATE)
    )


def _ensure_provider_batch_identity_index() -> None:
    index_state = _provider_batch_index_state()
    if index_state is not None and _is_exact_provider_batch_index(index_state):
        return
    if index_state is not None:
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_PROVIDER_BATCH_INDEX}"))
    op.execute(
        sa.text(
            f"""
            CREATE UNIQUE INDEX CONCURRENTLY {_PROVIDER_BATCH_INDEX}
            ON batch_jobs (
                (metadata->'provider_batch'->>'provider'),
                (metadata->'provider_batch'->>'provider_batch_id')
            )
            WHERE metadata->'provider_batch'->>'provider' IS NOT NULL
              AND metadata->'provider_batch'->>'provider_batch_id' IS NOT NULL
            """
        )
    )


def upgrade() -> None:
    duplicate_identity_count = (
        op.get_bind()
        .execute(
            sa.text(
                """
            SELECT COUNT(*)
            FROM (
                SELECT
                    metadata->'provider_batch'->>'provider' AS provider,
                    metadata->'provider_batch'->>'provider_batch_id' AS provider_batch_id
                FROM batch_jobs
                WHERE metadata->'provider_batch'->>'provider' IS NOT NULL
                  AND metadata->'provider_batch'->>'provider_batch_id' IS NOT NULL
                GROUP BY
                    metadata->'provider_batch'->>'provider',
                    metadata->'provider_batch'->>'provider_batch_id'
                HAVING COUNT(*) > 1
            ) AS duplicate_provider_batch_identities
            """
            )
        )
        .scalar_one()
    )
    if duplicate_identity_count:
        raise RuntimeError(
            "Cannot upgrade 0211_exact_provider_cost_precision safely: "
            f"found {duplicate_identity_count} duplicate non-null provider-batch identities"
        )

    for table, column, precision, scale in _NARROWED_COST_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=sa.Numeric(precision, scale),
            type_=_EXACT_COST_TYPE,
        )
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'submission_unknown', completed_at = NULL,
                processed_items = 0
            WHERE status = 'failed'
              AND abandonment_reason = 'provider_submission_outcome_unknown'
              AND jsonb_typeof(metadata->'provider_batch_submission') = 'object'
            """
        )
    )
    with op.get_context().autocommit_block():
        _ensure_provider_batch_identity_index()


def downgrade() -> None:
    connection = op.get_bind()
    incompatible_columns: list[str] = []
    for table, column, precision, scale in _NARROWED_COST_COLUMNS:
        integer_digits = precision - scale
        has_incompatible_value = connection.execute(
            sa.text(
                f"""
                SELECT EXISTS (
                    SELECT 1
                    FROM {table}
                    WHERE {column} IS NOT NULL
                      AND (
                          {column} <> round({column}, :scale)
                          OR abs({column}) >= power(10::numeric, :integer_digits)
                      )
                )
                """
            ),
            {"scale": scale, "integer_digits": integer_digits},
        ).scalar_one()
        if has_incompatible_value:
            incompatible_columns.append(f"{table}.{column} -> numeric({precision}, {scale})")

    if incompatible_columns:
        columns = ", ".join(incompatible_columns)
        raise RuntimeError(
            f"Cannot downgrade 0211_exact_provider_cost_precision safely: values in {columns} cannot round-trip exactly"
        )

    for table, column, precision, scale in _NARROWED_COST_COLUMNS:
        op.alter_column(
            table,
            column,
            existing_type=_EXACT_COST_TYPE,
            type_=sa.Numeric(precision, scale),
        )
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'failed', processed_items = total_items, completed_at = NOW()
            WHERE status = 'submission_unknown'
              AND abandonment_reason = 'provider_submission_outcome_unknown'
            """
        )
    )
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY uq_batch_jobs_provider_batch_identity"))
