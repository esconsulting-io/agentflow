"""Add llm_params to messages table

Revision ID: 4a5b6c7d8e9f
Revises: 003_new_agent_architecture
Create Date: 2025-10-18 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '4a5b6c7d8e9f'
down_revision = '003_new_agent_architecture'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add llm_params JSONB column to messages table
    op.add_column('messages', 
        sa.Column('llm_params', sa.JSON(), nullable=True)
    )


def downgrade() -> None:
    # Remove column
    op.drop_column('messages', 'llm_params')

