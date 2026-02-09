"""drop legacy tables and rename artifact columns

Revision ID: 041_drop_legacy_tables_rename_artifact_columns
Revises: 040_add_conversation_parts_table
Create Date: 2026-02-08

Completes the conversation_parts migration:
- Drops the legacy messages and tool_calls tables (all data was migrated to
  conversation_parts in migration 040).
- Drops the now-unused message_id column and index from attachments.
- Renames artifacts.created_by_message_id -> created_by_part_id and
  artifacts.updated_by_message_id -> updated_by_part_id to reflect the new
  data model.
"""

from alembic import op
import sqlalchemy as sa


revision = "041_drop_legacy_tables_rename_artifact_columns"
down_revision = "040_add_conversation_parts_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Drop message_id column from attachments (replaced by part_id in 040)
    #    Drop index first, then the FK constraint, then the column.
    op.drop_index("idx_attachments_message_id", table_name="attachments")
    op.drop_constraint(
        "attachments_message_id_fkey", "attachments", type_="foreignkey"
    )
    op.drop_column("attachments", "message_id")

    # 2. Rename artifact columns from *_message_id to *_part_id
    op.alter_column(
        "artifacts",
        "created_by_message_id",
        new_column_name="created_by_part_id",
    )
    op.alter_column(
        "artifacts",
        "updated_by_message_id",
        new_column_name="updated_by_part_id",
    )

    # 3. Drop legacy tables (order matters: tool_calls references messages)
    op.drop_table("tool_calls")
    op.drop_table("messages")


def downgrade() -> None:
    # Recreate messages table (minimal schema for FK references)
    op.create_table(
        "messages",
        sa.Column("message_id", sa.String(255), primary_key=True),
        sa.Column("conversation_id", sa.String(255), nullable=False),
        sa.Column("role", sa.String(50), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("tool_calls", sa.JSON),
        sa.Column("call_depth", sa.Integer, server_default="0"),
        sa.Column("timestamp", sa.DateTime, server_default=sa.func.now()),
        sa.Column("extra_metadata", sa.JSON),
        sa.Column("llm_params", sa.JSON),
        sa.Column("seq", sa.Integer, server_default="0"),
        sa.Column("call_id", sa.String(255)),
        sa.Column("root_call_id", sa.String(255)),
    )

    # Recreate tool_calls table (minimal schema)
    op.create_table(
        "tool_calls",
        sa.Column("call_id", sa.String(255), primary_key=True),
        sa.Column("conversation_id", sa.String(255), nullable=False),
        sa.Column("message_id", sa.String(255)),
        sa.Column("tool_name", sa.String(255), nullable=False),
        sa.Column("execution_type", sa.String(50), nullable=False),
        sa.Column("input_data", sa.JSON),
        sa.Column("output_data", sa.JSON),
        sa.Column("error_info", sa.JSON),
        sa.Column("parent_call_id", sa.String(255)),
        sa.Column("root_call_id", sa.String(255)),
        sa.Column("call_depth", sa.Integer, server_default="0"),
        sa.Column("started_at", sa.DateTime, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime),
        sa.Column("duration_ms", sa.Integer),
        sa.Column("status", sa.String(50)),
        sa.Column("display_metadata", sa.JSON),
        sa.Column("seq", sa.Integer, server_default="0"),
    )

    # Revert artifact column renames
    op.alter_column(
        "artifacts",
        "created_by_part_id",
        new_column_name="created_by_message_id",
    )
    op.alter_column(
        "artifacts",
        "updated_by_part_id",
        new_column_name="updated_by_message_id",
    )

    # Re-add message_id to attachments
    op.add_column(
        "attachments",
        sa.Column(
            "message_id",
            sa.String(255),
            sa.ForeignKey("messages.message_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("idx_attachments_message_id", "attachments", ["message_id"])
