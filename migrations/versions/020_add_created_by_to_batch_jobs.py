"""Add created_by_user_id to batch_jobs table

Revision ID: 020_add_created_by_to_batch_jobs
Revises: 019_add_batch_jobs
Create Date: 2025-11-24
"""
from alembic import op
import sqlalchemy as sa

revision = '020_add_created_by_to_batch_jobs'
down_revision = '019_add_batch_jobs'
branch_labels = None
depends_on = None

def upgrade():
    # Add created_by_user_id column
    op.add_column(
        'batch_jobs',
        sa.Column('created_by_user_id', sa.String(255), nullable=True)
    )
    
    # Add unique constraint on (job_id, item_index) for batch_job_items
    op.create_unique_constraint(
        'uq_batch_items_job_index',
        'batch_job_items',
        ['job_id', 'item_index']
    )

def downgrade():
    op.drop_constraint('uq_batch_items_job_index', 'batch_job_items', type_='unique')
    op.drop_column('batch_jobs', 'created_by_user_id')

