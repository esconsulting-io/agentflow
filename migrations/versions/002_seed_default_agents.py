"""Seed default agents with stable IDs

Revision ID: 002_seed_default_agents
Revises: 11fb71c3df8e
Create Date: 2025-01-13 21:00:00.000000

This migration seeds the database with default agents using stable, known IDs
from the legacy .agent_uuids.json file. This establishes the database as the
single source of truth for agent IDs.
"""
from alembic import op
import sqlalchemy as sa
from datetime import datetime


# revision identifiers, used by Alembic.
revision = '002_seed_default_agents'
down_revision = '11fb71c3df8e'
branch_labels = None
depends_on = None


# Default agent IDs and metadata from agent code
# Metadata extracted from @agent and @sub_agent decorators in agents/*.py
DEFAULT_AGENTS = [
    {
        'agent_id': '314c9222-262c-4110-822f-f81e34b7859f',
        'name': 'MainAgent',
        'description': 'The primary agent that orchestrates and coordinates with specialized sub-agents',
        'icon': 'command-line',
        'enable_planning': False,
        'enable_reasoning': False,
        'enable_reflection': False,
        'enable_retrieval': False,
        'llm_config': '{}',  # Default, will be updated by app
    },
    {
        'agent_id': '038f1be6-fe25-4fc2-af2b-6c9666705ec1',
        'name': 'MeetingsAgent',
        'description': 'A specialized AI assistant for querying and analyzing meeting data. Call this agent when you need to search meetings, analyze meeting patterns, find meetings by attendees or purpose, check ratings and feedback, or track follow-up tasks, agendas, and action items.',
        'icon': 'google_calendar',
        'custom_instructions': 'When answering questions about meetings: Bias toward answering directly using available data. Use meeting_purposes to map purpose names to purpose UUIDs. Use search_integration_records to resolve account names (e.g., Apple) to record UUIDs for recordId/recordIds filters. Use meetings for time-based queries and filters. Use get_meeting (by uuid) for full details. Infer reasonable defaults (e.g., today, this week, org timezone) if unspecified. Ask a clarifying question only when a required field is missing to proceed. Return concise, scannable results with name, time, attendees, and key details.',
        'enable_planning': False,
        'enable_reasoning': False,
        'enable_reflection': False,
        'enable_retrieval': False,
        'llm_config': '{}',
    },
    {
        'agent_id': '7fa82919-7a1f-4a8e-ab07-7ab97498d2ed',
        'name': 'SalesforceAgent',
        'description': 'A specialized AI assistant for interacting with Salesforce data. Call this agent when you need to query Salesforce objects (Accounts, Opportunities, Contacts, Leads, etc.) using SOQL, create new records in Salesforce, or update existing records.',
        'icon': 'salesforce',
        'enable_planning': False,
        'enable_reasoning': False,
        'enable_reflection': False,
        'enable_retrieval': False,
        'llm_config': '{"model": "openai/gpt-5-mini", "max_tokens": 2048}',
    },
    {
        'agent_id': 'd7908fea-8020-4832-be39-7e329947662e',
        'name': 'WordOfTheDayAgent',
        'description': 'Agent that provides daily word definitions and language learning',
        'icon': '📚',
        'enable_planning': False,
        'enable_reasoning': False,
        'enable_reflection': False,
        'enable_retrieval': False,
        'llm_config': '{}',
    },
    {
        'agent_id': 'a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c',
        'name': 'EmailsAgent',
        'description': 'A specialized AI assistant for email operations. Call this agent when you need to search emails, analyze email threads, manage inbox data, or interact with Gmail and other email providers.',
        'icon': 'envelope',
        'custom_instructions': 'When working with emails: Search and filter emails efficiently. Analyze thread context and relationships. Provide concise summaries of email content. Handle email metadata (from, to, subject, date) accurately. Respect user privacy and email sensitivity.',
        'enable_planning': False,
        'enable_reasoning': False,
        'enable_reflection': False,
        'enable_retrieval': False,
        'llm_config': '{}',
    },
]


def upgrade() -> None:
    """Seed default agents with stable IDs."""
    # Get database connection
    conn = op.get_bind()

    # Create timestamp string for SQL
    now_str = datetime.utcnow().isoformat()

    # Insert default agents with complete metadata
    # Using simple SQL with hardcoded values for migration reliability
    for agent in DEFAULT_AGENTS:
        # Escape single quotes in text fields
        desc = agent['description'].replace("'", "''")
        custom_inst = agent.get('custom_instructions', '').replace("'", "''")

        conn.execute(
            sa.text(f"""
                INSERT INTO agents (
                    agent_id, name, description, icon,
                    tool_count, sub_agent_count,
                    llm_config, custom_instructions,
                    enable_planning, enable_reasoning, enable_reflection, enable_retrieval,
                    created_at, updated_at, is_active
                ) VALUES (
                    '{agent['agent_id']}',
                    '{agent['name']}',
                    '{desc}',
                    '{agent['icon']}',
                    0, 0,
                    '{agent['llm_config']}'::json,
                    {f"'{custom_inst}'" if custom_inst else 'NULL'},
                    {agent.get('enable_planning', False)},
                    {agent.get('enable_reasoning', False)},
                    {agent.get('enable_reflection', False)},
                    {agent.get('enable_retrieval', False)},
                    '{now_str}', '{now_str}', true
                )
                ON CONFLICT (agent_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    icon = EXCLUDED.icon,
                    llm_config = EXCLUDED.llm_config,
                    custom_instructions = EXCLUDED.custom_instructions,
                    enable_planning = EXCLUDED.enable_planning,
                    enable_reasoning = EXCLUDED.enable_reasoning,
                    enable_reflection = EXCLUDED.enable_reflection,
                    enable_retrieval = EXCLUDED.enable_retrieval,
                    updated_at = EXCLUDED.updated_at
            """)
        )


def downgrade() -> None:
    """Remove default agents."""
    # Get database connection
    conn = op.get_bind()

    # Delete the default agents
    agent_ids = [agent['agent_id'] for agent in DEFAULT_AGENTS]
    placeholders = ', '.join([f"'{agent_id}'" for agent_id in agent_ids])

    conn.execute(
        sa.text(f"""
            DELETE FROM agents
            WHERE agent_id IN ({placeholders})
        """)
    )
