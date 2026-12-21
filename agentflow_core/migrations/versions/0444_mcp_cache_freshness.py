"""Honor modern MCP list freshness without widening credential authority."""

from alembic import op
import sqlalchemy as sa

revision = "0444_mcp_cache_freshness"
down_revision = "0443_agent_mcp_run_leases"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("mcp_credentials", sa.Column("tool_projection_refresh_after", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("mcp_credentials", "tool_projection_refresh_after")
