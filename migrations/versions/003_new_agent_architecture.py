"""New agent architecture schema

Revision ID: 003_new_agent_architecture
Revises: 002_seed_default_agents
Create Date: 2025-01-14 00:00:00.000000

This migration creates the proper schema for database-driven agents:
1. Adds agent_type column to agents table
2. Creates agent_relationships table for parent-child relationships
3. Creates agent_tools table for agent-tool associations
4. Migrates existing data to new structure
5. Sets up indexes for performance
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '003_new_agent_architecture'
down_revision = '002_seed_default_agents'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add agent_type column and create new tables for agent architecture."""

    # Step 1: Add agent_type column to agents table
    # Using a default value to handle existing rows
    op.add_column('agents',
        sa.Column('agent_type', sa.String(50), nullable=False, server_default='generic')
    )

    # Step 2: Create agent_relationships table for parent-child relationships
    # This replaces the hardcoded sub-agent decorator relationships
    op.create_table('agent_relationships',
        sa.Column('parent_id', sa.String(255), nullable=False),
        sa.Column('child_id', sa.String(255), nullable=False),
        sa.Column('relationship_type', sa.String(50), nullable=False, server_default='sub_agent'),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['parent_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['child_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('parent_id', 'child_id')
    )

    # Step 3: Create agent_tools table for agent-tool associations
    # This allows dynamic tool assignment from database
    op.create_table('agent_tools',
        sa.Column('agent_id', sa.String(255), nullable=False),
        sa.Column('tool_name', sa.String(255), nullable=False),
        sa.Column('config', postgresql.JSONB(), nullable=False, server_default='{}'),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['agent_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('agent_id', 'tool_name')
    )

    # Step 4: Update existing agents with correct agent_type based on their names
    # This migration maps known agent names to their types
    op.execute("""
        UPDATE agents SET agent_type = CASE
            WHEN name = 'MainAgent' THEN 'master'
            WHEN name = 'SalesforceAgent' THEN 'salesforce'
            WHEN name = 'MeetingsAgent' THEN 'meetings'
            WHEN name = 'EmailsAgent' THEN 'emails'
            WHEN name = 'WordOfTheDayAgent' THEN 'secret'
            ELSE 'generic'
        END
    """)

    # Step 5: Insert agent relationships based on current knowledge
    # MainAgent is the master that coordinates with sub-agents
    # This replaces the @sub_agent(master="MainAgent") decorators
    op.execute("""
        INSERT INTO agent_relationships (parent_id, child_id, relationship_type)
        SELECT
            (SELECT agent_id FROM agents WHERE name = 'MainAgent'),
            agent_id,
            'sub_agent'
        FROM agents
        WHERE name IN ('SalesforceAgent', 'MeetingsAgent', 'EmailsAgent', 'WordOfTheDayAgent')
        AND EXISTS (SELECT 1 FROM agents WHERE name = 'MainAgent')
    """)

    # Step 6: Create indexes for performance
    op.create_index('idx_agent_type', 'agents', ['agent_type'])
    op.create_index('idx_agent_relationships_parent', 'agent_relationships', ['parent_id'])
    op.create_index('idx_agent_relationships_child', 'agent_relationships', ['child_id'])
    op.create_index('idx_agent_tools_agent', 'agent_tools', ['agent_id'])
    op.create_index('idx_agent_tools_active', 'agent_tools', ['is_active'])


def downgrade() -> None:
    """Rollback the agent architecture changes."""

    # Drop indexes first
    op.drop_index('idx_agent_tools_active', table_name='agent_tools')
    op.drop_index('idx_agent_tools_agent', table_name='agent_tools')
    op.drop_index('idx_agent_relationships_child', table_name='agent_relationships')
    op.drop_index('idx_agent_relationships_parent', table_name='agent_relationships')
    op.drop_index('idx_agent_type', table_name='agents')

    # Drop tables (CASCADE will handle foreign key constraints)
    op.drop_table('agent_tools')
    op.drop_table('agent_relationships')

    # Drop agent_type column from agents table
    op.drop_column('agents', 'agent_type')
