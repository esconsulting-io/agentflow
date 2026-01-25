"""Add tools table for persistent tool storage

Revision ID: 012_add_tools_table
Revises: 011_subagent_multitenancy
Create Date: 2025-11-12 15:30:00.000000

This migration creates the tools table to persist user-created tools.
Tools can be created via UI or API and will survive server restarts.

Tool types:
- System tools: Code-based tools from tools/ directory (is_system_tool=True)
- User tools: Created via UI/API, tenant-scoped (is_system_tool=False)
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '012_add_tools_table'
down_revision = '011_subagent_multitenancy'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create tools table with full persistence support."""
    
    # Create tools table
    op.create_table(
        'tools',
        sa.Column('tool_id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('agent_id', sa.String(255), sa.ForeignKey('agents.agent_id', ondelete='CASCADE'), nullable=False),
        sa.Column('tenant_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=True),
        sa.Column('created_by_user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        
        # Tool identification
        sa.Column('name', sa.String(255), nullable=False),
        sa.Column('description', sa.Text, nullable=True),
        
        # Tool implementation
        sa.Column('function_code', sa.Text, nullable=False),
        
        # Tool configuration (JSON)
        sa.Column('configuration', postgresql.JSONB, nullable=True),
        # configuration includes: tags, group, icon, icon_color, icon_variant, animation_type,
        # args_schema, param_descriptions, examples, secure_execution, execution_timeout,
        # llm_usage, credentials, approval_config
        
        # Classification
        sa.Column('is_system_tool', sa.Boolean, default=False, nullable=False),
        sa.Column('tool_type', sa.String(50), default='custom', nullable=False),
        # tool_type: 'custom', 'integration', 'utility', 'research', etc.
        
        # Metadata
        sa.Column('created_at', sa.DateTime, server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
        sa.Column('is_active', sa.Boolean, default=True, nullable=False),
        sa.Column('metadata', postgresql.JSONB, nullable=True),
    )
    
    # Create indexes for performance
    op.create_index('idx_tools_agent_id', 'tools', ['agent_id'])
    op.create_index('idx_tools_tenant_id', 'tools', ['tenant_id'])
    op.create_index('idx_tools_name', 'tools', ['name'])
    op.create_index('idx_tools_system_tool', 'tools', ['is_system_tool'])
    op.create_index('idx_tools_is_active', 'tools', ['is_active'])
    op.create_index('idx_tools_tool_type', 'tools', ['tool_type'])
    op.create_index('idx_tools_created_by_user', 'tools', ['created_by_user_id'])
    op.create_index('idx_tools_tenant_system', 'tools', ['tenant_id', 'is_system_tool'])
    op.create_index('idx_tools_agent_active', 'tools', ['agent_id', 'is_active'])
    
    # Unique constraint: tool name must be unique per agent
    op.create_index('idx_tools_agent_name_unique', 'tools', ['agent_id', 'name'], unique=True)


def downgrade() -> None:
    """Remove tools table."""
    op.drop_table('tools')

