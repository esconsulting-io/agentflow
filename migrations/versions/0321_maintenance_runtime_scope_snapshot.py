"""Persist sleep-time runtime scope for safe restart recovery."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0321_maintenance_runtime_scope_snapshot"
down_revision = "0320_main_conversation_merge"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "conversation_maintenance_progress",
        sa.Column("runtime_scope_snapshot", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "conversation_maintenance_progress",
        sa.Column("runtime_scope_snapshot_recorded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("conversation_maintenance_progress", "runtime_scope_snapshot_recorded")
    op.drop_column("conversation_maintenance_progress", "runtime_scope_snapshot")
