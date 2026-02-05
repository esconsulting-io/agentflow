"""Make attachment conversation_id nullable for universal uploads

Revision ID: 037_make_attachment_conversation_nullable
Revises: 036_make_attachment_message_id_nullable
Create Date: 2026-02-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "037_make_attachment_conversation_nullable"
down_revision: Union[str, None] = "036_make_attachment_message_id_nullable"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Drop existing FK constraint
    op.drop_constraint(
        'attachments_conversation_id_fkey',
        'attachments',
        type_='foreignkey'
    )
    
    # Make column nullable
    op.alter_column(
        'attachments',
        'conversation_id',
        existing_type=sa.String(255),
        nullable=True,
    )
    
    # Re-add FK constraint with ON DELETE SET NULL
    op.create_foreign_key(
        'attachments_conversation_id_fkey',
        'attachments',
        'conversations',
        ['conversation_id'],
        ['conversation_id'],
        ondelete='SET NULL'
    )


def downgrade() -> None:
    # Drop FK constraint
    op.drop_constraint(
        'attachments_conversation_id_fkey',
        'attachments',
        type_='foreignkey'
    )
    
    # Make column NOT NULL (this will fail if there are NULL values)
    op.alter_column(
        'attachments',
        'conversation_id',
        existing_type=sa.String(255),
        nullable=False,
    )
    
    # Re-add FK constraint with ON DELETE CASCADE
    op.create_foreign_key(
        'attachments_conversation_id_fkey',
        'attachments',
        'conversations',
        ['conversation_id'],
        ['conversation_id'],
        ondelete='CASCADE'
    )
