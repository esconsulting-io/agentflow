"""Rename agents.target_conversation_messages to agents.keep_messages."""

from alembic import op
import sqlalchemy as sa

revision = "0062_rename_target_conversation_messages_to_keep_messages"
down_revision = "0061_conversation_parts_replaced_at"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.alter_column(
        "agents",
        "target_conversation_messages",
        new_column_name="keep_messages",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("30"),
    )
    # Re-anchor the column default to match the MemoryConfig default. Existing
    # rows keep whatever value they had; only future inserts that rely on the
    # column default pick up the new value.
    op.alter_column(
        "agents",
        "keep_messages",
        existing_type=sa.Integer(),
        existing_nullable=False,
        server_default=sa.text("5"),
    )


def downgrade() -> None:
    op.alter_column(
        "agents",
        "keep_messages",
        new_column_name="target_conversation_messages",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("5"),
    )
    op.alter_column(
        "agents",
        "target_conversation_messages",
        existing_type=sa.Integer(),
        existing_nullable=False,
        server_default=sa.text("30"),
    )
