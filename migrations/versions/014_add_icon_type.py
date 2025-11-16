"""Add icon_type to agents for custom SVG support

Revision ID: 014_add_icon_type
Revises: 013_add_tasks_agent
Create Date: 2025-11-16 15:55:00.000000

This migration adds icon_type column to agents table to support:
- heroicon: Default Heroicons (most agents/tools)
- custom: Custom SVG from /assets/icons/tools/{icon}.svg
- provider: LLM provider icons from /assets/icons/providers/{icon}_white.svg
- emoji: Unicode emoji character
- url: Full URL to external icon resource
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '014_add_icon_type'
down_revision = '013_add_tasks_agent'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add icon_type column to agents table."""
    
    # Add icon_type column with default 'heroicon'
    op.add_column(
        'agents',
        sa.Column('icon_type', sa.String(length=50), nullable=False, server_default='heroicon')
    )
    
    # Update specific agents to use custom icons
    conn = op.get_bind()
    
    # SalesforceAgent uses custom Salesforce icon
    conn.execute(
        sa.text("""
            UPDATE agents
            SET icon_type = 'custom'
            WHERE name = 'SalesforceAgent' AND icon = 'salesforce'
        """)
    )
    
    # MeetingsAgent uses custom Google Calendar icon
    conn.execute(
        sa.text("""
            UPDATE agents
            SET icon_type = 'custom'
            WHERE name = 'MeetingsAgent' AND icon = 'google_calendar'
        """)
    )
    
    # EmailsAgent uses heroicon (default)
    # MainAgent uses heroicon (default)
    # WordOfTheDayAgent uses emoji
    conn.execute(
        sa.text("""
            UPDATE agents
            SET icon_type = 'emoji'
            WHERE name = 'WordOfTheDayAgent' AND icon LIKE '%📚%'
        """)
    )
    
    # Create index for icon_type for faster filtering
    op.create_index('idx_agents_icon_type', 'agents', ['icon_type'], unique=False)


def downgrade() -> None:
    """Remove icon_type column from agents table."""
    
    # Drop index first
    op.drop_index('idx_agents_icon_type', table_name='agents')
    
    # Drop column
    op.drop_column('agents', 'icon_type')

