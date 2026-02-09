"""add conversation parts table

Revision ID: 040_add_conversation_parts_table
Revises: 039_drop_artifact_message_foreign_keys
Create Date: 2026-02-08

Adds the unified conversation_parts table that replaces both messages and
tool_calls for new code paths. Also adds part_id FK column to attachments.
Migrates existing data from messages + tool_calls into conversation_parts.
"""

from alembic import op
import sqlalchemy as sa


revision = "040_add_conversation_parts_table"
down_revision = "039_drop_artifact_message_foreign_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Create conversation_parts table
    op.create_table(
        "conversation_parts",
        sa.Column("part_id", sa.String(255), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("part_type", sa.String(50), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("content", sa.Text),
        sa.Column("enrichment_data", sa.JSON),
        sa.Column("call_id", sa.String(255)),
        sa.Column("parent_call_id", sa.String(255)),
        sa.Column("root_call_id", sa.String(255)),
        sa.Column("tool_name", sa.String(255)),
        sa.Column("input_data", sa.JSON),
        sa.Column("output_data", sa.JSON),
        sa.Column("error_info", sa.JSON),
        sa.Column("status", sa.String(50)),
        sa.Column("started_at", sa.DateTime, server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime),
        sa.Column("duration_ms", sa.Integer),
        sa.Column("display_metadata", sa.JSON),
        sa.Column("extra_metadata", sa.JSON),
        # Check constraints
        sa.CheckConstraint(
            "part_type IN ('user', 'system', 'agent', 'tool', 'sub_agent')",
            name="check_part_type",
        ),
        sa.CheckConstraint(
            "status IS NULL OR status IN ('running', 'completed', 'failed', 'cancelled')",
            name="check_part_status",
        ),
        sa.CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="check_part_duration_positive"),
    )

    # 2. Create indexes
    op.create_index("idx_cp_conversation_id", "conversation_parts", ["conversation_id"])
    op.create_index("idx_cp_conversation_seq", "conversation_parts", ["conversation_id", "seq"])
    op.create_index("idx_cp_parent_call_id", "conversation_parts", ["parent_call_id"])
    op.create_index("idx_cp_root_call_id", "conversation_parts", ["root_call_id"])
    op.create_index("idx_cp_call_id", "conversation_parts", ["call_id"])
    op.create_index("idx_cp_part_type", "conversation_parts", ["part_type"])
    op.create_index("idx_cp_tool_name", "conversation_parts", ["tool_name"])
    op.create_index("idx_cp_status", "conversation_parts", ["status"])
    op.create_index("idx_cp_started_at", "conversation_parts", ["started_at"])
    op.create_index(
        "idx_cp_conversation_tool_type",
        "conversation_parts",
        ["conversation_id", "tool_name", "part_type"],
    )

    # 3. Add part_id column to attachments (alongside existing message_id)
    op.add_column(
        "attachments",
        sa.Column(
            "part_id",
            sa.String(255),
            sa.ForeignKey("conversation_parts.part_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("idx_attachments_part_id", "attachments", ["part_id"])

    # 4. Migrate data from messages + tool_calls into conversation_parts.
    # This is a best-effort migration for existing data. New data will be
    # written directly to conversation_parts by the application.
    conn = op.get_bind()

    # 4a. Migrate user messages -> part_type='user'
    conn.execute(
        sa.text("""
            INSERT INTO conversation_parts
                (part_id, conversation_id, part_type, seq, content,
                 call_id, root_call_id, started_at, extra_metadata)
            SELECT
                message_id, conversation_id, 'user', seq, content,
                call_id, root_call_id, timestamp, extra_metadata
            FROM messages
            WHERE role = 'user'
        """)
    )

    # 4b. Migrate assistant messages -> part_type='agent'
    # These are the final concatenated responses; single part per message.
    conn.execute(
        sa.text("""
            INSERT INTO conversation_parts
                (part_id, conversation_id, part_type, seq, content,
                 call_id, root_call_id, started_at, extra_metadata)
            SELECT
                message_id, conversation_id, 'agent', seq, content,
                call_id, root_call_id, timestamp, extra_metadata
            FROM messages
            WHERE role = 'assistant' AND call_depth = 0
        """)
    )

    # 4c. Migrate tool_calls with execution_type='tool' -> part_type='tool'
    conn.execute(
        sa.text("""
            INSERT INTO conversation_parts
                (part_id, conversation_id, part_type, seq, content,
                 call_id, parent_call_id, root_call_id,
                 tool_name, input_data, output_data, error_info,
                 status, started_at, completed_at, duration_ms,
                 display_metadata)
            SELECT
                call_id, conversation_id, 'tool', seq, NULL,
                call_id, parent_call_id, root_call_id,
                tool_name, input_data, output_data, error_info,
                status, started_at, completed_at, duration_ms,
                display_metadata
            FROM tool_calls
            WHERE execution_type = 'tool'
        """)
    )

    # 4d. Migrate tool_calls with execution_type IN ('sub_agent', 'agent') -> part_type='sub_agent'
    conn.execute(
        sa.text("""
            INSERT INTO conversation_parts
                (part_id, conversation_id, part_type, seq, content,
                 call_id, parent_call_id, root_call_id,
                 tool_name, input_data, output_data, error_info,
                 status, started_at, completed_at, duration_ms,
                 display_metadata)
            SELECT
                call_id, conversation_id, 'sub_agent', seq, NULL,
                call_id, parent_call_id, root_call_id,
                tool_name, input_data, output_data, error_info,
                status, started_at, completed_at, duration_ms,
                display_metadata
            FROM tool_calls
            WHERE execution_type IN ('sub_agent', 'agent')
        """)
    )


def downgrade() -> None:
    op.drop_index("idx_attachments_part_id", table_name="attachments")
    op.drop_column("attachments", "part_id")
    op.drop_table("conversation_parts")
