"""Rename artifacts.streaming_status to artifacts.in_progress_status."""

from alembic import op
import sqlalchemy as sa

revision = "0063_rename_streaming_status_column"
down_revision = "0062_rename_target_conversation_messages_to_keep_messages"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.alter_column(
        "artifacts",
        "streaming_status",
        new_column_name="in_progress_status",
        existing_type=sa.String(64),
        existing_nullable=False,
        existing_server_default="",
    )


def downgrade() -> None:
    op.alter_column(
        "artifacts",
        "in_progress_status",
        new_column_name="streaming_status",
        existing_type=sa.String(64),
        existing_nullable=False,
        existing_server_default="",
    )
