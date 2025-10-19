"""Add display_metadata to tool_calls

Revision ID: 6f7g8h9i0j1k
Revises: 5b6c7d8e9f0a
Create Date: 2025-10-18

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '6f7g8h9i0j1k'
down_revision = '5b6c7d8e9f0a'
branch_labels = None
depends_on = None


def upgrade():
    """Add display_metadata JSON column to tool_calls table."""
    op.add_column('tool_calls', sa.Column('display_metadata', postgresql.JSON, nullable=True))


def downgrade():
    """Remove display_metadata column from tool_calls table."""
    op.drop_column('tool_calls', 'display_metadata')

