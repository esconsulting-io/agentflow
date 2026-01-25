"""Remove unused examples column from agents table.

The examples column was defined but never consistently used.
Agent examples are better handled through documentation or
the system_prompt/custom_instructions fields.

Revision ID: 029_remove_examples
Revises: 028_prompt_configs
Create Date: 2026-01-23
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '029_remove_examples'
down_revision = '028_prompt_configs'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column('agents', 'examples')


def downgrade() -> None:
    op.add_column('agents', sa.Column('examples', sa.JSON(), nullable=True))
