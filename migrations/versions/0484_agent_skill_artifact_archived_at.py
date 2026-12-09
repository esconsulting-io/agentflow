"""Expand: ``agent_skills.archived_at`` and ``agent_artifacts.archived_at`` become the links' lifecycle column (CQ-093).

An agent's skill or artifact link was live while ``is_active``; removing one cleared the flag and re-adding set it
again on the same row. This expand step adds ``archived_at timestamptz`` to both link tables (NULL = linked, set =
removed; the row stays so a removal is remembered), backfills it from the flag, and installs a BEFORE INSERT OR
UPDATE trigger per table that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The plain ``is_active`` index of each table is rebuilt (concurrently) as a live-link index on ``agent_id`` WHERE
``archived_at IS NULL``, the shape every reader uses; with the trigger it covers the rows the flag index selected.
A later contract revision drops ``is_active`` and the triggers.

Revision ID: 0484_agent_skill_artifact_archived_at
Revises: 0482_mention_type_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0484_agent_skill_artifact_archived_at"
down_revision = "0482_mention_type_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_TABLES = ("agent_skills", "agent_artifacts")
# Per table: (live index, the is_active index it replaces), each as (name, CREATE statement).
_INDEXES = {
    table: (
        (
            f"idx_{table}_live",
            f"CREATE INDEX CONCURRENTLY idx_{table}_live ON {table} (agent_id) WHERE archived_at IS NULL",
        ),
        (
            f"idx_{table}_active",
            f"CREATE INDEX CONCURRENTLY idx_{table}_active ON {table} (is_active)",
        ),
    )
    for table in _TABLES
}


def _function(table: str) -> str:
    return f"{table}_sync_archived_at"


def upgrade() -> None:
    for table in _TABLES:
        function = _function(table)
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS archived_at timestamptz")
        op.execute(f"UPDATE {table} SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {function}() RETURNS trigger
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
        op.execute(f"DROP TRIGGER IF EXISTS {function} ON {table}")
        op.execute(
            f"CREATE TRIGGER {function} BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    for table in _TABLES:
        live, legacy = _INDEXES[table]
        create_index_concurrently(*live)
        drop_index_concurrently(legacy[0])


def downgrade() -> None:
    for table in _TABLES:
        function = _function(table)
        op.execute(f"DROP TRIGGER IF EXISTS {function} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {function}()")
        op.execute(f"UPDATE {table} SET is_active = (archived_at IS NULL)")
    for table in _TABLES:
        live, legacy = _INDEXES[table]
        create_index_concurrently(*legacy)
        drop_index_concurrently(live[0])
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS archived_at")
