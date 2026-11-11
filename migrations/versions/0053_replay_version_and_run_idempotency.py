"""Add replay freshness and active run idempotency.

Revision ID: 0053_replay_version_and_run_idempotency
Revises: 0052_batch_job_scale_indexes
Create Date: 2026-05-03
"""

from alembic import op
import sqlalchemy as sa

revision = "0053_replay_version_and_run_idempotency"
down_revision = "0052_batch_job_scale_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("replay_version", sa.BigInteger(), nullable=False, server_default="0"),
    )
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_conversation_runs_open_message
                ON conversation_runs (conversation_id, message_id)
                WHERE message_id IS NOT NULL
                  AND status IN ('queued', 'running', 'waiting_for_user')
                """
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS uq_conversation_runs_open_message"))
    op.drop_column("conversations", "replay_version")
