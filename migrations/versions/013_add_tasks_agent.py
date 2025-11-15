"""Add TasksAgent to system

Revision ID: 013_add_tasks_agent
Revises: 012_add_tools_table
Create Date: 2025-01-15 00:00:00.000000

This migration adds the TasksAgent as a sub-agent of MainAgent.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '013_add_tasks_agent'
down_revision = '012_add_tools_table'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add TasksAgent to the system."""
    
    # Step 1: Insert TasksAgent if it doesn't already exist
    op.execute("""
        INSERT INTO agents (agent_id, name, agent_type, config, metadata, created_at, updated_at, is_active)
        SELECT
            gen_random_uuid()::text,
            'TasksAgent',
            'tasks',
            '{"model": "openai/gpt-5-mini", "temperature": 1.0, "max_tokens": 16000, "capabilities": {"retrieval": false, "planning": false, "reasoning": false, "reflection": false}, "custom_instructions": "When managing tasks:\\n- Call list_tasks without parameters to get all tasks, or with completed=false for outstanding tasks only.\\n- Answer task questions directly rather than asking for more information.\\n- Present results concisely with task name, status, due date, and assignees.\\n- When creating tasks, the name is required; other fields are optional."}'::jsonb,
            '{}'::jsonb,
            CURRENT_TIMESTAMP,
            CURRENT_TIMESTAMP,
            true
        WHERE NOT EXISTS (
            SELECT 1 FROM agents WHERE name = 'TasksAgent'
        )
    """)
    
    # Step 2: Create agent relationship between MainAgent and TasksAgent
    op.execute("""
        INSERT INTO agent_relationships (parent_id, child_id, relationship_type)
        SELECT
            (SELECT agent_id FROM agents WHERE name = 'MainAgent'),
            (SELECT agent_id FROM agents WHERE name = 'TasksAgent'),
            'sub_agent'
        WHERE EXISTS (SELECT 1 FROM agents WHERE name = 'MainAgent')
        AND EXISTS (SELECT 1 FROM agents WHERE name = 'TasksAgent')
        AND NOT EXISTS (
            SELECT 1 FROM agent_relationships
            WHERE parent_id = (SELECT agent_id FROM agents WHERE name = 'MainAgent')
            AND child_id = (SELECT agent_id FROM agents WHERE name = 'TasksAgent')
        )
    """)


def downgrade() -> None:
    """Remove TasksAgent from the system."""
    
    # Remove agent relationship
    op.execute("""
        DELETE FROM agent_relationships
        WHERE child_id = (SELECT agent_id FROM agents WHERE name = 'TasksAgent')
    """)
    
    # Remove TasksAgent
    op.execute("""
        DELETE FROM agents WHERE name = 'TasksAgent'
    """)

