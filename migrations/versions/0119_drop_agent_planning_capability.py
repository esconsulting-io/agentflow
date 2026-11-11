"""Drop agent planning capability flag.

Revision ID: 0119_drop_agent_planning_capability
Revises: 0116_mention_manifest_display_contract
Create Date: 2026-07-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0119_drop_agent_planning_capability"
down_revision = "0116_mention_manifest_display_contract"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_agents_enable_planning")
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS enable_planning")


def downgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("enable_planning", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.alter_column("agents", "enable_planning", server_default=None)
    op.create_index("idx_agents_enable_planning", "agents", ["enable_planning"])
