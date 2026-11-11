"""Split history replay freshness into append and structural cursors.

Revision ID: 0120_split_history_replay_versions
Revises: 0119_drop_agent_planning_capability
Create Date: 2026-07-05
"""

from alembic import op
import sqlalchemy as sa

revision = "0120_split_history_replay_versions"
down_revision = "0119_drop_agent_planning_capability"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("append_seq", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "conversations",
        sa.Column("structural_version", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
               SET append_seq = replay_version,
                   structural_version = replay_version
            """
        )
    )


def downgrade() -> None:
    op.drop_column("conversations", "structural_version")
    op.drop_column("conversations", "append_seq")
