"""Expand: ``agents.archived_at`` becomes the agent's lifecycle column (ES-1021, DATA-5).

An agent was live while ``is_active``; a retired agent (for example a system agent a migration retired) kept its row
with the flag cleared. Deleting an agent is a hard delete and is unchanged. This expand step adds ``archived_at
timestamptz`` (NULL = live), backfills it from the flag, and installs a BEFORE INSERT OR UPDATE trigger that keeps
``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

``agents`` is a small catalog table, so the backfill is one statement. The plain ``is_active`` index is dropped:
nothing filters on the boolean alone, and the table is small enough that liveness needs no index of its own. A later
contract revision drops ``is_active`` and the trigger.

Revision ID: 0504_agent_archived_at
Revises: 0503_conversation_archived_at_fill
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0504_agent_archived_at"
down_revision = "0503_conversation_archived_at_fill"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "agents_sync_archived_at"
_LEGACY_INDEX = ("idx_agents_is_active", "CREATE INDEX CONCURRENTLY idx_agents_is_active ON agents (is_active)")


def upgrade() -> None:
    op.execute("ALTER TABLE agents ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE agents SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON agents")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE OF is_active, archived_at ON agents "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    drop_index_concurrently(_LEGACY_INDEX[0])


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON agents")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE agents SET is_active = (archived_at IS NULL)")
    create_index_concurrently(*_LEGACY_INDEX)
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS archived_at")
