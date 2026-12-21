"""Persist user-specific OAuth MCP tool access projections."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0189_mcp_user_tool_access"
down_revision = "0188_mcp_auth_method_ownership"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_constraint("check_mcp_credentials_status", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_status",
        "mcp_credentials",
        "status IN ('active', 'disabled', 'needs_reauth', 'pending_projection')",
    )
    op.add_column(
        "mcp_credentials",
        sa.Column("oauth_grant_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    # Preserve existing grants and give each one an identity. The projection
    # refresh worker will discover its exact tool set; invalid/expired tokens
    # naturally transition to needs_reauth during that refresh.
    op.execute(
        """
        UPDATE mcp_credentials
        SET oauth_grant_id = gen_random_uuid(), updated_at = NOW()
        WHERE auth_type = 'oauth'
          AND status = 'active'
          AND oauth_grant_id IS NULL
        """
    )
    op.create_table(
        "mcp_user_tool_access",
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("remote_tool_name", sa.String(length=255), nullable=False),
        sa.Column("tool_digest", sa.String(length=64), nullable=False),
        sa.Column("credential_grant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("discovered_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "user_id", "remote_tool_name"),
        sa.CheckConstraint(
            "user_id = btrim(user_id) AND user_id <> ''",
            name="check_mcp_user_tool_access_user_id",
        ),
        sa.CheckConstraint(
            "tool_digest ~ '^[0-9a-f]{64}$'",
            name="check_mcp_user_tool_access_digest",
        ),
    )


def downgrade() -> None:
    op.drop_table("mcp_user_tool_access")
    op.drop_column("mcp_credentials", "oauth_grant_id")
    op.execute("UPDATE mcp_credentials SET status = 'needs_reauth' WHERE status = 'pending_projection'")
    op.drop_constraint("check_mcp_credentials_status", "mcp_credentials", type_="check")
    op.create_check_constraint(
        "check_mcp_credentials_status",
        "mcp_credentials",
        "status IN ('active', 'disabled', 'needs_reauth')",
    )
