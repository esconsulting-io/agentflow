"""Seed default agents with stable IDs (minimal bootstrap)

Revision ID: 002_seed_default_agents
Revises: 11fb71c3df8e
Create Date: 2025-01-13 21:00:00.000000

This migration creates minimal agent records (agent_id + name) with stable IDs.
All other agent configuration (agent_type, description, icon, system_prompt, etc.)
is populated by the seed_system_agents.py script during tenant provisioning.

This separation ensures:
1. Stable agent IDs for FK relationships
2. Configuration stays in sync with code decorators
3. No stale data in migrations
"""
from alembic import op
import sqlalchemy as sa
from datetime import datetime


# revision identifiers, used by Alembic.
revision = '002_seed_default_agents'
down_revision = '11fb71c3df8e'
branch_labels = None
depends_on = None


# Minimal agent bootstrap data - just IDs and names.
# All other config comes from seed_system_agents.py during provisioning.
DEFAULT_AGENTS = [
    {
        'agent_id': '314c9222-262c-4110-822f-f81e34b7859f',
        'name': 'MainAgent',
    },
    {
        'agent_id': '038f1be6-fe25-4fc2-af2b-6c9666705ec1',
        'name': 'MeetingsAgent',
    },
    {
        'agent_id': '7fa82919-7a1f-4a8e-ab07-7ab97498d2ed',
        'name': 'SalesforceAgent',
    },
    {
        'agent_id': 'd7908fea-8020-4832-be39-7e329947662e',
        'name': 'WordOfTheDayAgent',
    },
    {
        'agent_id': 'a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c',
        'name': 'EmailsAgent',
    },
]


def upgrade() -> None:
    """Seed minimal agent records with stable IDs."""
    conn = op.get_bind()

    for agent in DEFAULT_AGENTS:
        conn.execute(
            sa.text("""
                INSERT INTO agents (
                    agent_id, name
                ) VALUES (
                    :agent_id, :name
                )
                ON CONFLICT (agent_id) DO NOTHING
            """),
            {
                'agent_id': agent['agent_id'],
                'name': agent['name'],
            }
        )


def downgrade() -> None:
    """Remove default agents."""
    conn = op.get_bind()
    agent_ids = [agent['agent_id'] for agent in DEFAULT_AGENTS]
    placeholders = ', '.join([f"'{agent_id}'" for agent_id in agent_ids])

    conn.execute(
        sa.text(f"""
            DELETE FROM agents
            WHERE agent_id IN ({placeholders})
        """)
    )
