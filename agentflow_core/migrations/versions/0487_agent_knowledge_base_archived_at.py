"""Expand: ``agent_knowledge_bases.archived_at`` becomes the knowledge base link's lifecycle column (CQ-093).

An agent's knowledge base link was live while ``is_active``; removing a knowledge base cleared the flag and re-adding
set it again on the same row. This expand step adds ``archived_at timestamptz`` (NULL = linked, set = removed; the row
stays so a removal is remembered), backfills it from the flag (``updated_at`` is the last time the flag moved), and
installs a BEFORE INSERT OR UPDATE trigger that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The plain ``is_active`` index is rebuilt (concurrently) as a live-link index on ``agent_id`` WHERE
``archived_at IS NULL``, the shape every reader uses; with the trigger it covers the rows the flag index selected.
No ``ON CONFLICT`` arbiter involves ``is_active``: every upsert targets the ``(agent_id, knowledge_base_id)`` primary
key, which this step leaves alone. A later contract revision drops ``is_active`` and the trigger.

Revision ID: 0487_agent_knowledge_base_archived_at
Revises: 0486_drop_kb_chunk_metadata_gin
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0487_agent_knowledge_base_archived_at"
down_revision = "0486_drop_kb_chunk_metadata_gin"
branch_labels = None
depends_on = None
backward_compatible = True

_TABLE = "agent_knowledge_bases"
_FUNCTION = "agent_knowledge_bases_sync_archived_at"
_LIVE_INDEX = (
    "idx_agent_knowledge_bases_live",
    "CREATE INDEX CONCURRENTLY idx_agent_knowledge_bases_live ON agent_knowledge_bases (agent_id) "
    "WHERE archived_at IS NULL",
)
_LEGACY_INDEX = (
    "idx_agent_knowledge_bases_active",
    "CREATE INDEX CONCURRENTLY idx_agent_knowledge_bases_active ON agent_knowledge_bases (is_active)",
)


def upgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute(f"UPDATE {_TABLE} SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON {_TABLE}")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON {_TABLE} FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    create_index_concurrently(*_LIVE_INDEX)
    drop_index_concurrently(_LEGACY_INDEX[0])


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON {_TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute(f"UPDATE {_TABLE} SET is_active = (archived_at IS NULL)")
    create_index_concurrently(*_LEGACY_INDEX)
    drop_index_concurrently(_LIVE_INDEX[0])
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS archived_at")
