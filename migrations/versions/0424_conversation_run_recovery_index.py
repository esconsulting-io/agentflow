"""Bound recovery run clocks and recent-list scans to their conversation."""

from alembic import op
import sqlalchemy as sa

revision = "0424_conversation_run_recovery_index"
down_revision = "0423_artifact_control_recovery"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "idx_conversation_runs_recovery_updated",
            "conversation_runs",
            ["conversation_id", sa.text("updated_at DESC"), sa.text("id DESC")],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "idx_conversation_runs_recovery_updated", table_name="conversation_runs", postgresql_concurrently=True
        )
