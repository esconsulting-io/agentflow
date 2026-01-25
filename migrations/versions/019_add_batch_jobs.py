"""Add batch_jobs tables for async processing

Revision ID: 019
Revises: 018
Create Date: 2025-11-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '019_add_batch_jobs'
down_revision = '018_add_llm_configurations'
branch_labels = None
depends_on = None

def upgrade():
    # Create batch_jobs table
    op.create_table(
        'batch_jobs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('job_id', sa.String(36), nullable=False, unique=True),
        sa.Column('tenant_id', sa.String(255), nullable=False, index=True),
        sa.Column('status', sa.String(50), nullable=False),  # queued, processing, completed, failed
        sa.Column('total_items', sa.Integer(), nullable=False),
        sa.Column('processed_items', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('metadata', postgresql.JSONB(), nullable=True),  # Template, model, etc.
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('completed_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.Index('ix_batch_jobs_job_id', 'job_id'),
        sa.Index('ix_batch_jobs_tenant_status', 'tenant_id', 'status'),
        sa.Index('ix_batch_jobs_created', 'created_at'),
    )

    # Create batch_job_items table
    op.create_table(
        'batch_job_items',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('job_id', sa.String(36), nullable=False, index=True),
        sa.Column('item_index', sa.Integer(), nullable=False),
        sa.Column('item_data', postgresql.JSONB(), nullable=False),  # Original input
        sa.Column('status', sa.String(50), nullable=False),  # pending, processing, completed, failed
        sa.Column('result', postgresql.JSONB(), nullable=True),  # LLM output
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('processed_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.Index('ix_batch_items_job_index', 'job_id', 'item_index'),
        sa.Index('ix_batch_items_status', 'status'),
    )

def downgrade():
    op.drop_table('batch_job_items')
    op.drop_table('batch_jobs')
