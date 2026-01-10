"""Add seq and root_call_id columns for deterministic ordering

Revision ID: 022_add_seq_and_root_call_id
Revises: 021_seed_dev_tenant_and_user
Create Date: 2026-01-10

Adds:
- messages.seq (INTEGER NOT NULL) - monotonically increasing within conversation
- messages.root_call_id (VARCHAR) - links assistant message to its execution root
- tool_calls.seq (INTEGER NOT NULL) - monotonically increasing within conversation

These columns enable deterministic ordering for conversation reconstruction
without relying on timestamp heuristics.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '022_add_seq_and_root_call_id'
down_revision = '021_seed_dev_tenant_and_user'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add seq for ordering (NOT NULL with server_default for migration)
    op.add_column('messages', sa.Column('seq', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('tool_calls', sa.Column('seq', sa.Integer(), nullable=False, server_default='0'))
    
    # Add root_call_id to messages (tool_calls already has it)
    op.add_column('messages', sa.Column('root_call_id', sa.String(255), nullable=True))
    
    # Indexes for efficient queries
    op.create_index('idx_messages_conversation_seq', 'messages', ['conversation_id', 'seq'])
    op.create_index('idx_messages_root_call_id', 'messages', ['root_call_id'])
    op.create_index('idx_tool_calls_conversation_seq', 'tool_calls', ['conversation_id', 'seq'])
    
    # Remove server_default after adding column (clean slate - DB will be wiped)
    op.alter_column('messages', 'seq', server_default=None)
    op.alter_column('tool_calls', 'seq', server_default=None)


def downgrade() -> None:
    # Remove indexes
    op.drop_index('idx_tool_calls_conversation_seq', table_name='tool_calls')
    op.drop_index('idx_messages_root_call_id', table_name='messages')
    op.drop_index('idx_messages_conversation_seq', table_name='messages')
    
    # Remove columns
    op.drop_column('messages', 'root_call_id')
    op.drop_column('tool_calls', 'seq')
    op.drop_column('messages', 'seq')
