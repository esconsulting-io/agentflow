"""Key agent tool assignments by immutable tool IDs.

Revision ID: 0126_agent_tool_ids
Revises: 0125_drop_user_tool_settings
Create Date: 2026-07-10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0126_agent_tool_ids"
down_revision = "0125_drop_user_tool_settings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("agent_tools", sa.Column("tool_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute(
        """
        UPDATE agent_tools
        SET tool_id = tools.id
        FROM tools
        WHERE tools.name = agent_tools.tool_name
        """
    )
    op.alter_column("agent_tools", "tool_id", nullable=False)
    op.drop_constraint("agent_tools_pkey", "agent_tools", type_="primary")
    op.drop_constraint("fk_agent_tools_tool_name_tools_name", "agent_tools", type_="foreignkey")
    op.drop_column("agent_tools", "tool_name")
    op.create_primary_key("agent_tools_pkey", "agent_tools", ["agent_id", "tool_id"])
    op.create_foreign_key(
        "fk_agent_tools_tool_id_tools_id",
        "agent_tools",
        "tools",
        ["tool_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("idx_agent_tools_tool", "agent_tools", ["tool_id"])


def downgrade() -> None:
    op.add_column("agent_tools", sa.Column("tool_name", sa.String(length=255), nullable=True))
    op.execute(
        """
        UPDATE agent_tools
        SET tool_name = tools.name
        FROM tools
        WHERE tools.id = agent_tools.tool_id
        """
    )
    op.alter_column("agent_tools", "tool_name", nullable=False)
    op.drop_index("idx_agent_tools_tool", table_name="agent_tools")
    op.drop_constraint("agent_tools_pkey", "agent_tools", type_="primary")
    op.drop_constraint("fk_agent_tools_tool_id_tools_id", "agent_tools", type_="foreignkey")
    op.drop_column("agent_tools", "tool_id")
    op.create_primary_key("agent_tools_pkey", "agent_tools", ["agent_id", "tool_name"])
    op.create_foreign_key(
        "fk_agent_tools_tool_name_tools_name",
        "agent_tools",
        "tools",
        ["tool_name"],
        ["name"],
        ondelete="CASCADE",
        onupdate="CASCADE",
    )
