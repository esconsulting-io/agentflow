"""Backfill user-agent tool assignment rows.

Revision ID: 0083_backfill_user_agent_tool_assignments
Revises: 0082_agent_subagent_enablement
Create Date: 2026-06-03
"""

from __future__ import annotations

from alembic import op

revision = "0083_backfill_user_agent_tool_assignments"
down_revision = "0082_agent_subagent_enablement"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("""
        INSERT INTO agent_tools (agent_id, tool_name, config, is_active, created_at, updated_at)
        SELECT
            agents.id,
            selected_tools.tool_name,
            '{}'::jsonb,
            true,
            CURRENT_TIMESTAMP,
            CURRENT_TIMESTAMP
        FROM agents
        CROSS JOIN LATERAL jsonb_array_elements_text(
            CASE
                WHEN jsonb_typeof(agents.extra_metadata::jsonb -> 'tool_assignments') = 'array'
                    THEN agents.extra_metadata::jsonb -> 'tool_assignments'
                ELSE '[]'::jsonb
            END
        ) AS selected_tools(tool_name)
        WHERE agents.is_active = true
        ON CONFLICT (agent_id, tool_name) DO NOTHING
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Migration 0083 backfilled agent_tools rows from agent metadata and cannot be safely reversed. "
        "Restore from a database backup if this data migration must be undone."
    )
