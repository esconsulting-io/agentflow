"""Ensure EmailsAgent uses Gmail icon

Revision ID: 024_fix_emails_agent_gmail_icon
Revises: 023_add_call_id_to_messages
Create Date: 2026-01-11

Ensures the EmailsAgent record is branded correctly by setting:
- icon = 'gmail'
- icon_type = 'custom'
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "024_fix_emails_agent_gmail_icon"
down_revision = "023_add_call_id_to_messages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE agents
            SET icon = 'gmail', icon_type = 'custom'
            WHERE name = 'EmailsAgent'
              AND (
                icon IS NULL OR icon <> 'gmail'
                OR icon_type IS NULL OR icon_type <> 'custom'
              )
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE agents
            SET icon = 'envelope', icon_type = 'heroicon'
            WHERE name = 'EmailsAgent' AND icon = 'gmail'
            """
        )
    )

