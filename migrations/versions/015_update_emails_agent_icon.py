"""Update EmailsAgent icon to Gmail

Revision ID: 015_update_emails_agent_icon
Revises: 014_add_icon_type
Create Date: 2025-01-17 12:00:00.000000

Updates EmailsAgent to use the Gmail icon with custom icon_type for
consistent branding across the application.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '015_update_emails_agent_icon'
down_revision = '014_add_icon_type'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Update EmailsAgent to use Gmail icon with custom icon_type."""
    
    conn = op.get_bind()
    
    # Update EmailsAgent icon from 'envelope' to 'gmail' and set icon_type to 'custom'
    conn.execute(
        sa.text("""
            UPDATE agents
            SET icon = 'gmail', icon_type = 'custom'
            WHERE name = 'EmailsAgent' AND icon = 'envelope'
        """)
    )


def downgrade() -> None:
    """Revert EmailsAgent icon back to envelope with heroicon type."""
    
    conn = op.get_bind()
    
    # Revert EmailsAgent icon back to envelope
    conn.execute(
        sa.text("""
            UPDATE agents
            SET icon = 'envelope', icon_type = 'heroicon'
            WHERE name = 'EmailsAgent' AND icon = 'gmail'
        """)
    )

