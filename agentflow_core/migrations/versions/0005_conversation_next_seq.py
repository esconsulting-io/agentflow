"""Add atomic per-conversation sequence cursor.

Revision ID: 0005_conversation_next_seq
Revises: 0004_batch_job_timestamptz
Create Date: 2026-02-15
"""

from alembic import op
import sqlalchemy as sa

revision = "0005_conversation_next_seq"
down_revision = "0004_batch_job_timestamptz"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("next_seq", sa.Integer(), nullable=True),
    )

    # Backfill cursor from existing conversation_parts so new allocations are monotonic.
    op.execute(
        sa.text(
            """
            UPDATE conversations c
            SET next_seq = COALESCE((
                SELECT MAX(cp.seq) + 1
                FROM conversation_parts cp
                WHERE cp.conversation_id = c.conversation_id
            ), 0)
            """
        )
    )

    op.execute(
        sa.text(
            """
            ALTER TABLE conversations
            ALTER COLUMN next_seq SET DEFAULT 0
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE conversations
            ALTER COLUMN next_seq SET NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_column("conversations", "next_seq")
