"""Drop agent enable_retrieval flag.

Revision ID: 0048_drop_agent_enable_retrieval
Revises: 0047_system_event_part_type
Create Date: 2026-05-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0048_drop_agent_enable_retrieval"
down_revision = "0047_system_event_part_type"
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
    op.alter_column("agents", "enable_retrieval", server_default=None)
    op.create_index("idx_agents_enable_retrieval", "agents", ["enable_retrieval"])
