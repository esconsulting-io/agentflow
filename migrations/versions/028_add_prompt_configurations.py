"""Add prompt_configurations table for persistent prompt config storage.

With database-per-tenant architecture, prompt configurations are stored
per-tenant automatically (each tenant has their own database).

Revision ID: 028_prompt_configs
Revises: 027_no_tenant
Create Date: 2026-01-23
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '028_prompt_configs'
down_revision = '027_no_tenant'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'prompt_configurations',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('config_key', sa.String(length=255), nullable=False, unique=True),  # agent_id or agent_id:subagent_id
        sa.Column('selected_blocks', postgresql.JSONB(), nullable=False),
        sa.Column('include_datetime', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('custom_instructions', sa.Text(), nullable=True),
        sa.Column('block_overrides', postgresql.JSONB(), nullable=True),
        sa.Column('custom_blocks', postgresql.JSONB(), nullable=True),
        sa.Column('block_order', postgresql.JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
    )


def downgrade() -> None:
    op.drop_table('prompt_configurations')
