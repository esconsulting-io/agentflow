"""Remove the reverted maintenance workload budget schema.

Revision 0223 reached the AgentFlow dev databases before its application
feature was reverted, so its revision ID must remain in Alembic history. This
forward revision removes the now-unused column, constraint, and partial index.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0228_drop_maintenance_workload_budget"
down_revision = "0224_scoped_knowledge_base_ownership"
branch_labels = None
depends_on = None
backward_compatible = False

_WORKLOAD_INDEX = "llm_usage_events_named_workload_month_idx"
_BUDGET_CONSTRAINT = "tenant_config_maintenance_budget_check"


def upgrade() -> None:
    # PostgreSQL rejects DROP INDEX CONCURRENTLY inside a transaction block.
    # Removing the index first also keeps the later column-only table lock brief.
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_WORKLOAD_INDEX}"))

    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute(
        sa.text(
            f"""
            ALTER TABLE tenant_config
                DROP CONSTRAINT IF EXISTS {_BUDGET_CONSTRAINT},
                DROP COLUMN IF EXISTS maintenance_monthly_budget_usd
            """
        )
    )


def downgrade() -> None:
    # This half is retry-safe because entering the autocommit block commits the
    # table DDL before the concurrent index build, while Alembic updates its
    # version marker only after downgrade() returns.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute(
        sa.text(
            """
            ALTER TABLE tenant_config
                ADD COLUMN IF NOT EXISTS maintenance_monthly_budget_usd NUMERIC(10, 2)
            """
        )
    )
    op.execute(
        sa.text(
            f"""
            DO $ddl$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conrelid = 'tenant_config'::regclass
                      AND conname = '{_BUDGET_CONSTRAINT}'
                ) THEN
                    ALTER TABLE tenant_config
                        ADD CONSTRAINT {_BUDGET_CONSTRAINT}
                        CHECK (
                            maintenance_monthly_budget_usd IS NULL
                            OR maintenance_monthly_budget_usd >= 0
                        );
                END IF;
            END;
            $ddl$
            """
        )
    )
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")

    with op.get_context().autocommit_block():
        # Replace any invalid remnant left by an interrupted concurrent build.
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_WORKLOAD_INDEX}"))
        op.execute(
            sa.text(
                f"""
                CREATE INDEX CONCURRENTLY {_WORKLOAD_INDEX}
                ON llm_usage_events (tenant_name, agent_name, created_at DESC)
                WHERE agent_name IS NOT NULL AND agent_id IS NULL
                """
            )
        )
