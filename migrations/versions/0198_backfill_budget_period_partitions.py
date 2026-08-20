"""Cover every historical usage month with budget period partitions.

0195 created the partitioned budget and rollup tables with no default partition
and seeded only the current and next month.  The activation backfill replays the
whole legacy ``llm_usage_events`` table into ``usage_rollup_events`` and
``usage_daily_rollups``, keyed by the event's own ``usage_day``.  On any database
with usage older than the migration month the very first backfill batch raises
``no partition of relation "usage_rollup_events" found for row`` and rolls back,
so activation never leaves ``backfilling`` and canonical admission never becomes
active -- which fails every provider call closed.

Create the missing months up front so an already-migrated database recovers on
deploy rather than waiting for the on-demand path in
``framework.budget.partitions``.

Also index the live-grant probe used by the idle-capacity sweep, which was
hitting the statement timeout for the same reason: no index carried
``counter_key``.

Revision ID: 0198_backfill_budget_period_partitions
Revises: 0197_opaque_runtime_session_generations
"""

from alembic import op
import sqlalchemy as sa

revision = "0198_backfill_budget_period_partitions"
down_revision = "0197_opaque_runtime_session_generations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            SELECT ensure_budget_period_partitions(month)
            FROM (
                SELECT DISTINCT date_trunc('month', created_at AT TIME ZONE 'UTC')::date AS month
                FROM llm_usage_events
                UNION
                SELECT date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                UNION
                SELECT (date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC') + INTERVAL '1 month')::date
            ) AS months
            ORDER BY month
            """
        )
    )

    # ``load_idle_granted_counters_in_session`` probes live grants by
    # ``(period_start, counter_key)``; the only partial index on that table leads
    # with ``(period_start, state)`` and omits ``counter_key``, so every candidate
    # balance scanned the whole period.  The sweep was hitting the statement
    # timeout in dev-next.  Both parents are small enough for a plain build, and
    # ``CREATE INDEX CONCURRENTLY`` is not supported on a partitioned parent.
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS budget_capacity_grants_live_counter_epoch_idx
                ON budget_capacity_grants (period_start, counter_key, redis_epoch)
                WHERE state IN ('issued', 'applied');
            CREATE INDEX IF NOT EXISTS budget_monthly_balances_idle_outstanding_idx
                ON budget_monthly_balances (period_start, counter_key)
                WHERE outstanding_granted_usd > 0;
            """
        )
    )


def downgrade() -> None:
    # Dropping partitions would delete rollup rows.  The upgrade only adds empty
    # partitions, so leaving them in place is the safe inverse.
    pass
