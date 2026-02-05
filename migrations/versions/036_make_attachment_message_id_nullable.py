"""Make attachment message_id nullable

Revision ID: 036_make_attachment_message_id_nullable
Revises: 035_drop_unused_message_columns
Create Date: 2025-02-02

Attachments are uploaded before a message is created, so message_id
must be nullable. The attachment is linked to a message when the
user sends a message that references the attachment.

Also updates FK constraint from CASCADE to SET NULL so deleting a message
doesn't delete the attachment.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '036_make_attachment_message_id_nullable'
down_revision = '035_drop_unused_msg_cols'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Make message_id nullable and update FK constraint to SET NULL."""
    # Drop existing FK constraint
    op.drop_constraint(
        'attachments_message_id_fkey',
        'attachments',
        type_='foreignkey'
    )
    
    # Make column nullable
    op.alter_column(
        'attachments',
        'message_id',
        existing_type=sa.String(255),
        nullable=True,
    )
    
    # Re-add FK constraint with ON DELETE SET NULL
    op.create_foreign_key(
        'attachments_message_id_fkey',
        'attachments',
        'messages',
        ['message_id'],
        ['message_id'],
        ondelete='SET NULL'
    )


def downgrade() -> None:
    """Make message_id NOT NULL and restore CASCADE (will fail if NULL values exist)."""
    # Drop FK constraint
    op.drop_constraint(
        'attachments_message_id_fkey',
        'attachments',
        type_='foreignkey'
    )
    
    # Make column NOT NULL
    op.alter_column(
        'attachments',
        'message_id',
        existing_type=sa.String(255),
        nullable=False,
    )
    
    # Re-add FK constraint with ON DELETE CASCADE
    op.create_foreign_key(
        'attachments_message_id_fkey',
        'attachments',
        'messages',
        ['message_id'],
        ['message_id'],
        ondelete='CASCADE'
    )
