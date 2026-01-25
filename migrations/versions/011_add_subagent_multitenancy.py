"""Add sub-agent multi-tenancy support

Revision ID: 011_subagent_multitenancy
Revises: 010_multitenant_migration
Create Date: 2024-11-11 16:00:00.000000

Adds tenant scoping to agents table to support:
- System agents (global, accessible to all tenants)
- User agents (tenant-scoped, created via UI)
- Dynamic vs code-based agent implementations
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '011_subagent_multitenancy'
down_revision = '010_multitenant_migration'
branch_labels = None
depends_on = None


# System agent UUIDs (from migration 002)
SYSTEM_AGENT_IDS = [
    '314c9222-262c-4110-822f-f81e34b7859f',  # MainAgent
    '038f1be6-fe25-4fc2-af2b-6c9666705ec1',  # MeetingsAgent
    '7fa82919-7a1f-4a8e-ab07-7ab97498d2ed',  # SalesforceAgent
    'a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c',  # EmailsAgent
    'd7908fea-8020-4832-be39-7e329947662e',  # WordOfTheDayAgent
]


def upgrade() -> None:
    # Add tenant_id column (nullable initially for existing agents)
    op.add_column('agents', sa.Column('tenant_id', postgresql.UUID(as_uuid=True), nullable=True))
    
    # Add created_by_user_id column
    op.add_column('agents', sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), nullable=True))
    
    # Add is_system_agent flag (default false for safety)
    op.add_column('agents', sa.Column('is_system_agent', sa.Boolean(), nullable=False, server_default=sa.text('false')))
    
    # Add implementation_type column
    op.add_column('agents', sa.Column('implementation_type', sa.String(length=50), nullable=False, server_default='code'))
    
    # Add foreign key constraints
    op.create_foreign_key(
        'fk_agents_tenant_id',
        'agents', 'tenants',
        ['tenant_id'], ['id'],
        ondelete='CASCADE'
    )
    op.create_foreign_key(
        'fk_agents_created_by_user_id',
        'agents', 'users',
        ['created_by_user_id'], ['id'],
        ondelete='SET NULL'
    )
    
    # Mark existing agents as system agents
    conn = op.get_bind()
    for agent_id in SYSTEM_AGENT_IDS:
        conn.execute(
            sa.text("""
                UPDATE agents 
                SET is_system_agent = true,
                    implementation_type = 'code'
                WHERE agent_id = :agent_id
            """),
            {"agent_id": agent_id}
        )
    
    # tenant_id stays nullable (system agents have NULL tenant_id)
    # user agents will have tenant_id when created via API
    
    # Create indexes for efficient filtering
    op.create_index('idx_agents_tenant_id', 'agents', ['tenant_id'])
    op.create_index('idx_agents_system_agent', 'agents', ['is_system_agent'])
    op.create_index('idx_agents_implementation_type', 'agents', ['implementation_type'])
    op.create_index('idx_agents_tenant_system', 'agents', ['tenant_id', 'is_system_agent'])


def downgrade() -> None:
    # Drop indexes
    op.drop_index('idx_agents_tenant_system', table_name='agents')
    op.drop_index('idx_agents_implementation_type', table_name='agents')
    op.drop_index('idx_agents_system_agent', table_name='agents')
    op.drop_index('idx_agents_tenant_id', table_name='agents')
    
    # Drop foreign keys
    op.drop_constraint('fk_agents_created_by_user_id', 'agents', type_='foreignkey')
    op.drop_constraint('fk_agents_tenant_id', 'agents', type_='foreignkey')
    
    # Drop columns
    op.drop_column('agents', 'implementation_type')
    op.drop_column('agents', 'is_system_agent')
    op.drop_column('agents', 'created_by_user_id')
    op.drop_column('agents', 'tenant_id')

