"""Add execution metrics latency-stage query index.

Revision ID: 0121_execution_metrics_latency_stage_query
Revises: 0120_split_history_replay_versions
Create Date: 2026-07-06
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0121_execution_metrics_latency_stage_query"
down_revision = "0120_split_history_replay_versions"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_execution_metrics_timestamp_type
                ON execution_metrics (timestamp, execution_type);
                """
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_execution_metrics_timestamp_type;"))
