"""Snapshot current exposed capabilities for existing MCP grants without disconnecting clients."""

from alembic import op

revision = "0440_snapshot_agent_mcp_grant_scopes"
down_revision = "0439_remove_mcp_credential_scope_policy"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        UPDATE agent_mcp_grants g SET scope = 'agentflow:read'
            || CASE WHEN e.enabled_tools ? 'ask_agent' THEN ' agentflow:run' ELSE '' END
            || CASE WHEN 'offline_access' = ANY(string_to_array(g.scope, ' ')) THEN ' offline_access' ELSE '' END
        FROM agent_mcp_exposures e WHERE e.agent_id = g.agent_id AND e.public_id = g.public_id
            AND 'agentflow:mcp' = ANY(string_to_array(g.scope, ' '))
    """)


def downgrade() -> None:
    """Retain the consent snapshot; reverting data would erase which grants authorized execution."""
