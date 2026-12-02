"""Persist server-level agent assignments, including resource-only MCP servers."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0441_agent_mcp_server_assignments"
down_revision = "0440_snapshot_agent_mcp_grant_scopes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "agent_mcp_servers",
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("initial_import_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("assigned_by_user_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_agent_mcp_servers_server_id", "agent_mcp_servers", ["server_id"])
    op.execute("""
        INSERT INTO agent_mcp_servers (agent_id, server_id, is_active)
        SELECT DISTINCT a.agent_id, s.id, true
        FROM agent_tools a JOIN tools t ON t.id = a.tool_id
        JOIN mcp_servers s ON s.id::text = t.configuration->'mcp'->>'server_id'
        WHERE a.is_active AND t.source = 'mcp_server' AND t.available AND t.archived_at IS NULL
    """)


def downgrade() -> None:
    op.drop_table("agent_mcp_servers")
