"""Add LLM configurations for multi-tenant API key management

Revision ID: 018_add_llm_configurations
Revises: 017_seed_default_knowledge_bases
Create Date: 2025-11-23

This migration adds the llm_configurations table to store tenant-specific
API keys and model preferences for LLM providers (OpenAI, Anthropic, Google, XAI).

Each tenant can optionally provide their own API keys, otherwise Syncly's
default keys from AWS Secrets Manager are used.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# Revision identifiers, used by Alembic.
revision = '018_add_llm_configurations'
down_revision = '017_seed_default_knowledge_bases'
branch_labels = None
depends_on = None


def upgrade():
    """Create llm_configurations table and related enums."""
    
    # Create enum types (if they don't already exist)
    op.execute("""
        DO $$ BEGIN
            CREATE TYPE llm_provider AS ENUM ('openai', 'anthropic', 'google', 'xai');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """)
    op.execute("""
        DO $$ BEGIN
            CREATE TYPE key_source_type AS ENUM ('syncly', 'tenant');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """)
    
    # Create table (enums already exist, so use checkfirst=False to prevent auto-creation)
    provider_enum = postgresql.ENUM('openai', 'anthropic', 'google', 'xai', name='llm_provider', create_type=False)
    key_source_enum = postgresql.ENUM('syncly', 'tenant', name='key_source_type', create_type=False)
    
    op.create_table(
        'llm_configurations',
        sa.Column('id', sa.Integer(), nullable=False, autoincrement=True),
        sa.Column('uuid', sa.String(36), nullable=False),
        sa.Column('tenant_id', sa.String(255), nullable=False),
        sa.Column('provider', provider_enum, nullable=False),
        sa.Column('encrypted_api_key', sa.Text(), nullable=True),
        sa.Column('key_source', key_source_enum, nullable=False, server_default='syncly'),
        sa.Column('model_preferences', postgresql.JSONB(), nullable=True),
        sa.Column('rate_limits', postgresql.JSONB(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('created_by_user_id', sa.String(255), nullable=False),
        sa.Column('updated_by_user_id', sa.String(255), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('deleted_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('uuid', name='uq_llm_configurations_uuid'),
    )
    
    # Create indexes
    op.create_index('ix_llm_configs_uuid', 'llm_configurations', ['uuid'])
    op.create_index('ix_llm_configs_tenant_id', 'llm_configurations', ['tenant_id'])
    op.create_index('ix_llm_configs_tenant_provider', 'llm_configurations', ['tenant_id', 'provider'])
    op.create_index('ix_llm_configs_active', 'llm_configurations', ['is_active'])
    op.create_index('ix_llm_configs_deleted', 'llm_configurations', ['deleted_at'])


def downgrade():
    """Drop llm_configurations table and related enums."""
    
    # Drop indexes
    op.drop_index('ix_llm_configs_deleted', table_name='llm_configurations')
    op.drop_index('ix_llm_configs_active', table_name='llm_configurations')
    op.drop_index('ix_llm_configs_tenant_provider', table_name='llm_configurations')
    op.drop_index('ix_llm_configs_tenant_id', table_name='llm_configurations')
    op.drop_index('ix_llm_configs_uuid', table_name='llm_configurations')
    
    # Drop table
    op.drop_table('llm_configurations')
    
    # Drop enum types
    op.execute('DROP TYPE key_source_type')
    op.execute('DROP TYPE llm_provider')


