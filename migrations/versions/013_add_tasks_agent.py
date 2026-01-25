"""Add TasksAgent to system (minimal bootstrap)

Revision ID: 013_add_tasks_agent
Revises: 012_add_tools_table
Create Date: 2025-01-15 00:00:00.000000

This migration adds the TasksAgent with a stable ID (agent_id + name only).
Full configuration is populated by seed_system_agents.py during provisioning.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '013_add_tasks_agent'
down_revision = '012_add_tools_table'
branch_labels = None
depends_on = None

# Stable ID for TasksAgent
TASKS_AGENT_ID = '96155560-637b-461f-825f-fb9dd68ccddb'


def upgrade() -> None:
    """Add TasksAgent minimal record."""
    
    # Insert TasksAgent with minimal data if it doesn't exist
    op.execute(f"""
        INSERT INTO agents (
            agent_id, name,
            is_system_agent, implementation_type,
            created_at, updated_at, is_active
        )
        SELECT
            '{TASKS_AGENT_ID}',
            'TasksAgent',
            true, 'code',
            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, true
        WHERE NOT EXISTS (
            SELECT 1 FROM agents WHERE name = 'TasksAgent'
        )
    """)
    
    # Create agent relationship between MainAgent and TasksAgent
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
