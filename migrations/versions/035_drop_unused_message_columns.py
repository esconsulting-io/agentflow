"""Drop unused tool_call_id and parent_call_id columns from messages table.

Revision ID: 035_drop_unused_msg_cols
Revises: 034_agent_kbs
Create Date: 2026-02-02

These columns were never populated:
- tool_call_id: Tool results are stored in tool_calls table, not as messages
- parent_call_id: Parent/child relationships are tracked in tool_calls table
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "035_drop_unused_msg_cols"
down_revision = "034_agent_kbs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop unused columns and their indexes from messages table."""
    
    # Drop indexes first
    op.execute('DROP INDEX IF EXISTS "idx_messages_tool_call_id"')
    op.execute('DROP INDEX IF EXISTS "idx_messages_parent_call_id"')
    
    # Drop columns
    op.drop_column("messages", "tool_call_id")
    op.drop_column("messages", "parent_call_id")


def downgrade() -> None:
    """Re-add tool_call_id and parent_call_id columns to messages table."""
    import sqlalchemy as sa
    
    # Add columns back
    op.add_column(
        "messages",
        sa.Column("tool_call_id", sa.String(255), nullable=True)
    )
    op.add_column(
        "messages",
        sa.Column("parent_call_id", sa.String(255), nullable=True)
    )
    
    # Recreate indexes
    op.create_index("idx_messages_tool_call_id", "messages", ["tool_call_id"])
    op.create_index("idx_messages_parent_call_id", "messages", ["parent_call_id"])
