"""Add settings tables for multi-tenant user preferences

Revision ID: 009_add_settings_tables
Revises: 008_enrichment_cache
Create Date: 2024-11-11 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
import uuid

# revision identifiers, used by Alembic.
revision = '009_add_settings_tables'
down_revision = '008_enrichment_cache'
branch_labels = None
depends_on = None


# Default settings schema
DEFAULT_SETTINGS = {
    "general": {
        "streamingEnabled": True,
        "verboseEnabled": True,
        "reasoningEffort": "minimal",
        "titleRegenerationInterval": 10
    },
    "appearance": {
        "chatBackgroundCss": ""
    },
    "capabilities": {
        "enableRetrieval": False,
        "enablePlanning": False,
        "enableReflection": False
    },
    "generation": {
        "maxTokensOverride": None,
        "topPOverride": None,
        "frequencyPenaltyOverride": None,
        "presencePenaltyOverride": None
    },
    "model": {
        "selectedModel": "openai/gpt-5-mini",
        "pinnedDefaultModel": None
    },
    "tools": {
        "selectedTools": []
    }
}


def upgrade() -> None:
    # Create tenants table
    op.create_table('tenants',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('name', sa.String(length=255), nullable=False, unique=True),
        sa.Column('auth0_tenant_id', sa.String(length=255), nullable=True, unique=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('extra_metadata', postgresql.JSONB(), nullable=True),
    )
    op.create_index('idx_tenants_name', 'tenants', ['name'], unique=True)
    op.create_index('idx_tenants_auth0_tenant_id', 'tenants', ['auth0_tenant_id'], unique=False)
    op.create_index('idx_tenants_is_active', 'tenants', ['is_active'], unique=False)
    
    # Create users table
    op.create_table('users',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('tenant_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('auth0_user_id', sa.String(length=255), nullable=False, unique=True),
        sa.Column('email', sa.String(length=255), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('extra_metadata', postgresql.JSONB(), nullable=True),
    )
    op.create_index('idx_users_tenant_id', 'users', ['tenant_id'], unique=False)
    op.create_index('idx_users_auth0_user_id', 'users', ['auth0_user_id'], unique=True)
    op.create_index('idx_users_email', 'users', ['email'], unique=False)
    op.create_index('idx_users_is_active', 'users', ['is_active'], unique=False)
    
    # Create tenant_settings table
    op.create_table('tenant_settings',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('tenant_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column('settings', postgresql.JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_index('idx_tenant_settings_tenant_id', 'tenant_settings', ['tenant_id'], unique=True)
    
    # Create user_settings table
    op.create_table('user_settings',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column('tenant_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('settings', postgresql.JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
    )
    op.create_index('idx_user_settings_user_id', 'user_settings', ['user_id'], unique=True)
    op.create_index('idx_user_settings_tenant_id', 'user_settings', ['tenant_id'], unique=False)
    
    # Seed default tenant for development/single-tenant mode
    conn = op.get_bind()
    default_tenant_id = str(uuid.uuid4())
    
    conn.execute(
        sa.text(
            """
            INSERT INTO tenants (id, name, is_active)
            VALUES (:id, :name, :is_active)
            ON CONFLICT (name) DO NOTHING
            """
        ),
        {"id": default_tenant_id, "name": "default", "is_active": True}
    )
    
    # Get the actual tenant ID (in case it already existed)
    result = conn.execute(
        sa.text("SELECT id FROM tenants WHERE name = 'default'")
    )
    row = result.fetchone()
    if row:
        default_tenant_id = str(row[0])
    
    # Seed default tenant settings
    import json
    settings_json = json.dumps(DEFAULT_SETTINGS)
    conn.execute(
        sa.text(
            """
            INSERT INTO tenant_settings (tenant_id, settings)
            VALUES (:tenant_id, CAST(:settings AS jsonb))
            ON CONFLICT (tenant_id) DO NOTHING
            """
        ),
        {"tenant_id": default_tenant_id, "settings": settings_json}
    )


def downgrade() -> None:
    # Drop tables in reverse order (respects foreign keys)
    op.drop_table('user_settings')
    op.drop_table('tenant_settings')
    op.drop_table('users')
    op.drop_table('tenants')

