"""Expand: ``agent_mcp_servers.archived_at`` becomes the assignment's lifecycle column (CQ-093 stage b, DATA-5).

An agent's explicit MCP server grant was live while ``is_active``. This expand step adds ``archived_at timestamptz``
(NULL = assigned, set = removed; the row stays so a removal is remembered), backfills it from the flag, and installs a
BEFORE INSERT OR UPDATE trigger that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

A later contract revision drops ``is_active`` and this trigger once no serving release reads it.

Revision ID: 0481_agent_mcp_server_archived_at
Revises: 0480_drop_legacy_lifecycle_columns
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0481_agent_mcp_server_archived_at"
down_revision = "0480_drop_legacy_lifecycle_columns"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "agent_mcp_servers_sync_archived_at"


def upgrade() -> None:
    op.execute("ALTER TABLE agent_mcp_servers ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE agent_mcp_servers SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.archived_at IS NULL AND NOT NEW.is_active THEN
                    NEW.archived_at := now();
                END IF;
            ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                  AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                NEW.archived_at := CASE WHEN NEW.is_active THEN NULL ELSE now() END;
            END IF;
            NEW.is_active := NEW.archived_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON agent_mcp_servers")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON agent_mcp_servers "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON agent_mcp_servers")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE agent_mcp_servers SET is_active = (archived_at IS NULL)")
    op.execute("ALTER TABLE agent_mcp_servers DROP COLUMN IF EXISTS archived_at")
