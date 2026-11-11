"""Drop enable_retrieval column from agents — retrieval is now always available.

Revision ID: 0023_drop_enable_retrieval
Revises: 0022_add_agent_artifacts
Create Date: 2026-04-19
"""

from alembic import op
import sqlalchemy as sa

revision = "0023_drop_enable_retrieval"
down_revision = "0022_add_agent_artifacts"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_agents_enable_retrieval")
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS enable_retrieval")


def downgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("enable_retrieval", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index("idx_agents_enable_retrieval", "agents", ["enable_retrieval"])
