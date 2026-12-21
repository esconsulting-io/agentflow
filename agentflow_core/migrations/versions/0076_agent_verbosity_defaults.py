"""Add agent verbosity defaults.

Revision ID: 0076_agent_verbosity_defaults
Revises: 0075_sub_agent_history_indexes
Create Date: 2026-05-26
"""

from alembic import op
import sqlalchemy as sa

revision = "0076_agent_verbosity_defaults"
down_revision = "0075_sub_agent_history_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("verbosity", sa.String(length=50), nullable=False, server_default="medium"),
    )
    op.execute(
        """
        UPDATE agents
        SET verbosity = 'low'
        WHERE id IN (
            SELECT DISTINCT child_id
            FROM agent_subagents
        )
        """
    )


def downgrade() -> None:
    op.drop_column("agents", "verbosity")
