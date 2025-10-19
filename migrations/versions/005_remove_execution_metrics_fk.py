"""Remove execution_metrics foreign key to tool_calls

Revision ID: 5b6c7d8e9f0a
Revises: 4a5b6c7d8e9f
Create Date: 2025-10-18 20:55:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '5b6c7d8e9f0a'
down_revision = '4a5b6c7d8e9f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Drop the foreign key constraint
    op.drop_constraint('execution_metrics_call_id_fkey', 'execution_metrics', type_='foreignkey')


def downgrade() -> None:
    # Restore the foreign key constraint
    op.create_foreign_key(
        'execution_metrics_call_id_fkey',
        'execution_metrics', 'tool_calls',
        ['call_id'], ['call_id'],
        ondelete='CASCADE'
    )

