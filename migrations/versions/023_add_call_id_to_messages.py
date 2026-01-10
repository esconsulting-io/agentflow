"""Add call_id column to messages

Revision ID: 023_add_call_id_to_messages
Revises: 022_add_seq_and_root_call_id
Create Date: 2026-01-10

Adds:
- messages.call_id (VARCHAR) - the execution's own call_id

This makes the schema symmetric with tool_calls:
- messages:   call_id, root_call_id, parent_call_id
- tool_calls: call_id, root_call_id, parent_call_id
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '023_add_call_id_to_messages'
down_revision = '022_add_seq_and_root_call_id'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add call_id column (nullable - user messages don't have one)
    op.add_column('messages', sa.Column('call_id', sa.String(255), nullable=True))
    
    # Index for efficient queries
    op.create_index('idx_messages_call_id', 'messages', ['call_id'])


def downgrade() -> None:
    op.drop_index('idx_messages_call_id', table_name='messages')
    op.drop_column('messages', 'call_id')
