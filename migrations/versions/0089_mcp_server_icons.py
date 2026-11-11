"""Add icons to MCP servers.

Revision ID: 0089_mcp_server_icons
Revises: 0088_memory_rows
Create Date: 2026-06-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0089_mcp_server_icons"
down_revision = "0088_memory_rows"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("mcp_servers", sa.Column("icon", sa.String(length=2048), nullable=True))


def downgrade() -> None:
    op.drop_column("mcp_servers", "icon")
