"""Track the last successful refresh of each OAuth user's MCP tool projection."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0191_mcp_projection_refresh"
down_revision = "0189_mcp_user_tool_access"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "mcp_credentials",
        sa.Column("tool_projection_refreshed_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "idx_mcp_credentials_projection_refresh_due",
        "mcp_credentials",
        ["tool_projection_refreshed_at", "updated_at"],
        postgresql_where=sa.text("auth_type = 'oauth' AND credential_scope = 'user' AND status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("idx_mcp_credentials_projection_refresh_due", table_name="mcp_credentials")
    op.drop_column("mcp_credentials", "tool_projection_refreshed_at")
