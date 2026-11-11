"""Partition scoped-runtime memory rows by canonical account scope.

Revision ID: 0193_memory_scope_partition
Revises: 0192a_conversation_scope_indexes
Create Date: 2026-08-12
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0193_memory_scope_partition"
down_revision = "0192a_conversation_scope_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # A previous form of this revision entered an autocommit block after adding
    # the column. If concurrent index creation was interrupted, PostgreSQL could
    # retain this column while Alembic left 0189 unstamped. The mutation must
    # therefore be safe to replay before the retry-safe 0189a index revision.
    op.execute(sa.text("ALTER TABLE memories ADD COLUMN IF NOT EXISTS scope_partition_key TEXT"))


def downgrade() -> None:
    op.drop_column("memories", "scope_partition_key")
