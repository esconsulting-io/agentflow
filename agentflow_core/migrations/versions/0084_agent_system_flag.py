"""Replace agent implementation type with system flag.

Revision ID: 0084_agent_system_flag
Revises: 0083_backfill_user_agent_tool_assignments
Create Date: 2026-06-03
"""

from __future__ import annotations

from alembic import op

revision = "0084_agent_system_flag"
down_revision = "0083_backfill_user_agent_tool_assignments"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'agents'
                  AND column_name = 'is_system_agent'
            ) THEN
                ALTER TABLE agents ADD COLUMN is_system_agent BOOLEAN;
            END IF;

            IF EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'agents'
                  AND column_name = 'implementation_type'
            ) THEN
                UPDATE agents
                SET is_system_agent = implementation_type = 'system'
                WHERE is_system_agent IS NULL;
            ELSE
                UPDATE agents
                SET is_system_agent = true
                WHERE is_system_agent IS NULL;
            END IF;

            ALTER TABLE agents
                ALTER COLUMN is_system_agent SET DEFAULT true,
                ALTER COLUMN is_system_agent SET NOT NULL;

            DROP INDEX IF EXISTS idx_agents_implementation_type;

            IF EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'agents'
                  AND column_name = 'implementation_type'
            ) THEN
                ALTER TABLE agents DROP COLUMN implementation_type;
            END IF;
        END $$;
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_agents_system_agent ON agents (is_system_agent)")


def downgrade() -> None:
    raise RuntimeError(
        "Migration 0084 replaces agents.implementation_type with agents.is_system_agent and cannot be safely reversed. "
        "Restore from a database backup if this schema migration must be undone."
    )
