"""Add tenant and user columns to conversations and knowledge_bases for multi-tenancy

Revision ID: 010_multitenant_migration
Revises: 009_add_settings_tables
Create Date: 2024-11-11 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '010_multitenant_migration'
down_revision = '009_add_settings_tables'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ============================================================================
    # CONVERSATIONS TABLE - Add tenant and user columns
    # ============================================================================
    
    # Add columns as nullable first (for existing data)
    op.add_column('conversations', sa.Column('tenant_id', postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column('conversations', sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=True))
    
    # Add foreign key constraints
    op.create_foreign_key(
        'fk_conversations_tenant_id',
        'conversations', 'tenants',
        ['tenant_id'], ['id'],
        ondelete='CASCADE'
    )
    op.create_foreign_key(
        'fk_conversations_user_id',
        'conversations', 'users',
        ['user_id'], ['id'],
        ondelete='SET NULL'
    )
    
    # Migrate existing conversations to default tenant
    conn = op.get_bind()
    result = conn.execute(sa.text("SELECT id FROM tenants WHERE name = 'default' LIMIT 1"))
    row = result.fetchone()
    
    if row:
        default_tenant_id = str(row[0])
        conn.execute(
            sa.text("""
                UPDATE conversations 
                SET tenant_id = :tenant_id
                WHERE tenant_id IS NULL
            """),
            {"tenant_id": default_tenant_id}
        )
    else:
        raise RuntimeError("Default tenant not found - run migration 009 first")
    
    # Make tenant_id NOT NULL after migration
    op.alter_column('conversations', 'tenant_id', nullable=False)
    # user_id stays nullable (for system-generated conversations)
    
    # Create indexes for efficient filtering
    op.create_index('idx_conversations_tenant_id', 'conversations', ['tenant_id'])
    op.create_index('idx_conversations_user_id', 'conversations', ['user_id'])
    op.create_index('idx_conversations_tenant_user', 'conversations', ['tenant_id', 'user_id'])
    op.create_index('idx_conversations_tenant_updated', 'conversations', ['tenant_id', sa.text('updated_at DESC')])
    
    # ============================================================================
    # KNOWLEDGE_BASES TABLE - Add tenant and user columns
    # ============================================================================
    
    # Add columns as nullable first
    op.add_column('knowledge_bases', sa.Column('tenant_id', postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column('knowledge_bases', sa.Column('is_public', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.add_column('knowledge_bases', sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), nullable=True))
    
    # Add foreign key constraints
    op.create_foreign_key(
        'fk_knowledge_bases_tenant_id',
        'knowledge_bases', 'tenants',
        ['tenant_id'], ['id'],
        ondelete='CASCADE'
    )
    op.create_foreign_key(
        'fk_knowledge_bases_created_by_user_id',
        'knowledge_bases', 'users',
        ['created_by_user_id'], ['id'],
        ondelete='SET NULL'
    )
    
    # Mark existing KBs as public and assign to default tenant
    if row:
        conn.execute(
            sa.text("""
                UPDATE knowledge_bases 
                SET is_public = true,
                    tenant_id = :tenant_id
                WHERE tenant_id IS NULL
            """),
            {"tenant_id": default_tenant_id}
        )
    
    # Make tenant_id NOT NULL after migration
    op.alter_column('knowledge_bases', 'tenant_id', nullable=False)
    
    # Create indexes for efficient filtering
    op.create_index('idx_knowledge_bases_tenant_id', 'knowledge_bases', ['tenant_id'])
    op.create_index('idx_knowledge_bases_public', 'knowledge_bases', ['is_public'])
    op.create_index('idx_knowledge_bases_tenant_public', 'knowledge_bases', ['tenant_id', 'is_public'])
    op.create_index('idx_knowledge_bases_created_by', 'knowledge_bases', ['created_by_user_id'])


def downgrade() -> None:
    # Drop indexes first
    op.drop_index('idx_knowledge_bases_created_by', table_name='knowledge_bases')
    op.drop_index('idx_knowledge_bases_tenant_public', table_name='knowledge_bases')
    op.drop_index('idx_knowledge_bases_public', table_name='knowledge_bases')
    op.drop_index('idx_knowledge_bases_tenant_id', table_name='knowledge_bases')
    
    op.drop_index('idx_conversations_tenant_updated', table_name='conversations')
    op.drop_index('idx_conversations_tenant_user', table_name='conversations')
    op.drop_index('idx_conversations_user_id', table_name='conversations')
    op.drop_index('idx_conversations_tenant_id', table_name='conversations')
    
    # Drop foreign keys
    op.drop_constraint('fk_knowledge_bases_created_by_user_id', 'knowledge_bases', type_='foreignkey')
    op.drop_constraint('fk_knowledge_bases_tenant_id', 'knowledge_bases', type_='foreignkey')
    op.drop_constraint('fk_conversations_user_id', 'conversations', type_='foreignkey')
    op.drop_constraint('fk_conversations_tenant_id', 'conversations', type_='foreignkey')
    
    # Drop columns
    op.drop_column('knowledge_bases', 'created_by_user_id')
    op.drop_column('knowledge_bases', 'is_public')
    op.drop_column('knowledge_bases', 'tenant_id')
    
    op.drop_column('conversations', 'user_id')
    op.drop_column('conversations', 'tenant_id')

