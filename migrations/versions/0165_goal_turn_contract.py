"""Add durable scheduling for undeclared goal turns.

Revision ID: 0165_goal_turn_contract
Revises: 0164_conversation_total_cost
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0165_goal_turn_contract"
down_revision = "0164_conversation_total_cost"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("batch_jobs", sa.Column("run_after", sa.DateTime(timezone=True), nullable=True))
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_tenant_status_created_at"))
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY idx_batch_jobs_tenant_status_created_at
                ON batch_jobs ((metadata->>'tenant_id'), status, created_at)
                INCLUDE (run_after)
                """
            )
        )
    op.drop_constraint("check_goal_continuations_wait_kind", "goal_continuations", type_="check")
    op.create_check_constraint(
        "check_goal_continuations_wait_kind",
        "goal_continuations",
        "wait_kind IS NULL OR wait_kind IN ('delay', 'wait_until', 'wait_for_any', 'system_recheck')",
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'cancelled',
                error = 'System recheck cancelled by schema downgrade',
                completed_at = NOW()
            WHERE metadata->>'operation' = 'goal_system_recheck'
              AND status IN ('queued', 'processing')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE goal_continuations
            SET status = 'failed',
                failed_at = NOW(),
                updated_at = NOW()
            WHERE wait_kind = 'system_recheck'
              AND status = 'active'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE goal_continuations
            SET wait_kind = NULL,
                updated_at = NOW()
            WHERE wait_kind = 'system_recheck'
            """
        )
    )
    op.drop_constraint("check_goal_continuations_wait_kind", "goal_continuations", type_="check")
    op.create_check_constraint(
        "check_goal_continuations_wait_kind",
        "goal_continuations",
        "wait_kind IS NULL OR wait_kind IN ('delay', 'wait_until', 'wait_for_any')",
    )
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_batch_jobs_tenant_status_created_at"))
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY idx_batch_jobs_tenant_status_created_at
                ON batch_jobs ((metadata->>'tenant_id'), status, created_at)
                """
            )
        )
    op.drop_column("batch_jobs", "run_after")
