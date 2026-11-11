"""MCP servers carry one ``available`` switch; a server whose ``status`` was ``active`` is available."""

from alembic import op
import sqlalchemy as sa

revision = "0330_mcp_server_available"
down_revision = "0329_tool_available"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_index("idx_mcp_servers_status", table_name="mcp_servers")
    op.drop_constraint("check_mcp_servers_status", "mcp_servers", type_="check")
    op.add_column("mcp_servers", sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute("UPDATE mcp_servers SET available = (status = 'active')")
    op.drop_column("mcp_servers", "status")
    op.create_index("idx_mcp_servers_available", "mcp_servers", ["available"])


def downgrade() -> None:
    op.drop_index("idx_mcp_servers_available", table_name="mcp_servers")
    op.add_column("mcp_servers", sa.Column("status", sa.String(length=32), nullable=False, server_default="active"))
    op.execute("UPDATE mcp_servers SET status = CASE WHEN available THEN 'active' ELSE 'disabled' END")
    op.drop_column("mcp_servers", "available")
    op.create_check_constraint("check_mcp_servers_status", "mcp_servers", "status IN ('active', 'disabled')")
    op.create_index("idx_mcp_servers_status", "mcp_servers", ["status"])
