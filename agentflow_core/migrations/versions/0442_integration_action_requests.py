"""Integration directory metadata, action requests and per-member failure evidence.

Additive state preserves existing credentials and conversations. OAuth flow grant
fences identify which first-discovery result may resolve a pending action.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0442_integration_action_requests"
down_revision = "0441_agent_mcp_server_assignments"
branch_labels = None
depends_on = None
backward_compatible = True


_CATALOG_SERVERS = [
    {"name": "amplitude", "endpoint": "https://mcp.amplitude.com/mcp", "catalog_id": "amplitude"},
    {"name": "atlassian", "endpoint": "https://mcp.atlassian.com/v1/mcp/authv2", "catalog_id": "atlassian"},
    {
        "name": "datadog",
        "endpoint": "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp?toolsets=apm,llmobs",
        "catalog_id": "datadog",
    },
    {"name": "figma", "endpoint": "https://mcp.figma.com/mcp", "catalog_id": "figma"},
    {"name": "linear", "endpoint": "https://mcp.linear.app/mcp", "catalog_id": "linear"},
    {"name": "notion", "endpoint": "https://mcp.notion.com/mcp", "catalog_id": "notion"},
    {"name": "posthog", "endpoint": "https://mcp.posthog.com/mcp", "catalog_id": "posthog"},
    {"name": "x_api", "endpoint": "https://api.x.com/mcp", "catalog_id": "x_api"},
]


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("mcp_servers", sa.Column("directory_topic", sa.String(24), nullable=False, server_default="tools"))
    op.add_column("mcp_servers", sa.Column("catalog_id", sa.String(64), nullable=True))
    op.get_bind().execute(
        sa.text("""
        UPDATE mcp_servers SET catalog_id = :catalog_id
        WHERE name = :name AND endpoint_url = :endpoint AND catalog_id IS NULL
    """),
        _CATALOG_SERVERS,
    )
    op.add_column("mcp_oauth_states", sa.Column("credential_grant_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_table(
        "integration_failure_ledger",
        sa.Column("user_id", sa.String(255), primary_key=True),
        sa.Column("entry_id", sa.String(128), primary_key=True),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("agent_id", sa.String(255), primary_key=True),
        sa.Column("conversation_id", sa.String(255), nullable=True),
        sa.Column("missing_capabilities", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("consecutive_failures >= 0", name="check_integration_failure_count"),
        sa.CheckConstraint(
            "reason IN ('transport', 'protocol', 'missing_capabilities', 'needs_reauth', 'not_connected')",
            name="check_integration_failure_reason",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(missing_capabilities) = 'array'", name="check_integration_failure_capabilities"
        ),
    )
    op.create_table(
        "integration_action_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id", sa.String(255), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("call_id", sa.String(255), nullable=False),
        sa.Column("root_call_id", sa.String(255), nullable=False),
        sa.Column("original_user_seq", sa.BigInteger(), nullable=False),
        sa.Column("topic", sa.String(24), nullable=False),
        sa.Column("trigger", sa.String(24), nullable=False),
        sa.Column("origin", sa.String(24), nullable=False),
        sa.Column("entries", postgresql.JSONB(), nullable=False),
        sa.Column("action_context", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_entry_id", sa.Text(), nullable=True),
        sa.Column("connected_part_id", sa.String(255), nullable=True),
        sa.Column("action_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("action_entry_id", sa.Text(), nullable=True),
        sa.Column("action_flow_id", sa.String(255), nullable=True),
        sa.Column("credential_grant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("connection_id", sa.String(255), nullable=True),
        sa.CheckConstraint("trigger IN ('user_asked', 'proactive')", name="check_integration_action_trigger"),
        sa.CheckConstraint("origin IN ('suggestion', 'tool_failure')", name="check_integration_action_origin"),
        sa.CheckConstraint("topic ~ '^[a-z]+( [a-z]+)?$'", name="check_integration_action_topic"),
        sa.CheckConstraint("jsonb_typeof(entries) = 'array'", name="check_integration_action_entries"),
        sa.CheckConstraint("jsonb_typeof(action_context) = 'object'", name="check_integration_action_context"),
        sa.UniqueConstraint("conversation_id", "root_call_id", "origin", name="uq_integration_action_turn_origin"),
    )
    op.create_index(
        "idx_integration_action_conversation_user",
        "integration_action_requests",
        ["conversation_id", "user_id", "created_at"],
    )
    op.create_index(
        "idx_integration_action_flow",
        "integration_action_requests",
        ["action_flow_id"],
        unique=True,
        postgresql_where=sa.text("action_flow_id IS NOT NULL"),
    )
    op.create_index(
        "idx_integration_action_pending_grant",
        "integration_action_requests",
        ["credential_grant_id"],
        postgresql_where=sa.text("resolved_at IS NULL AND dismissed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("integration_action_requests")
    op.drop_table("integration_failure_ledger")
    op.drop_column("mcp_oauth_states", "credential_grant_id")
    op.drop_column("mcp_servers", "catalog_id")
    op.drop_column("mcp_servers", "directory_topic")
