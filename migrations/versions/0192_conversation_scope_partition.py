"""Partition conversations by canonical scope.

The runtime policy snapshot itself is not created here: it is one row on
runtime_session_snapshots, created in 0197 alongside the session generation
fencing that shares it.

Revision ID: 0192_conversation_scope_partition
Revises: 0191_mcp_projection_refresh
Create Date: 2026-08-12
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0192_conversation_scope_partition"
down_revision = "0191_mcp_projection_refresh"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("conversations", sa.Column("scope_partition_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("conversations", "scope_partition_key")
