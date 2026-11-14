"""Add an optional OAuth resource indicator to MCP servers."""

from alembic import op
import sqlalchemy as sa

revision = "0345_mcp_oauth_resource"
down_revision = "0344_delete_root_skill_md_support_files"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("mcp_servers", sa.Column("oauth_resource", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("mcp_servers", "oauth_resource")
