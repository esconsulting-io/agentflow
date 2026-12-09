"""Expand: ``skills.archived_at`` becomes the skill's lifecycle column (CQ-093 stage c, DATA-5).

A catalog skill was live while ``is_active``; deleting a skill, or retiring a system skill the code no longer ships,
cleared the flag. This expand step adds ``archived_at timestamptz`` (NULL = live), backfills it from the flag, and
installs a BEFORE INSERT OR UPDATE trigger that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The one-live-row-per-name unique index is rebuilt (concurrently) on ``archived_at IS NULL``; with the trigger it is
the same row set the old ``is_active`` index covered. No ``ON CONFLICT`` uses the old index as an arbiter (skill
upserts conflict on ``id``), so it is dropped here, with the plain ``is_active`` index. The two composite indexes
that paired ``is_active`` with ``available`` and ``is_system_skill`` are rebuilt on ``archived_at``. A later contract
revision drops ``is_active`` and the trigger.

Revision ID: 0493_skill_archived_at
Revises: 0492_guardrail_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0493_skill_archived_at"
down_revision = "0492_guardrail_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "skills_sync_archived_at"
# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_LIVE_INDEXES = (
    (
        "idx_skills_live_name",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_skills_live_name ON skills (name) WHERE archived_at IS NULL",
    ),
    (
        "idx_skills_available_archived",
        "CREATE INDEX CONCURRENTLY idx_skills_available_archived ON skills (available, archived_at)",
    ),
    (
        "idx_skills_system_archived",
        "CREATE INDEX CONCURRENTLY idx_skills_system_archived ON skills (is_system_skill, archived_at)",
    ),
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_skills_active_name",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_skills_active_name ON skills (name) WHERE is_active = true",
    ),
    (
        "idx_skills_available_active",
        "CREATE INDEX CONCURRENTLY idx_skills_available_active ON skills (available, is_active)",
    ),
    (
        "idx_skills_system_active",
        "CREATE INDEX CONCURRENTLY idx_skills_system_active ON skills (is_system_skill, is_active)",
    ),
    (
        "idx_skills_is_active",
        "CREATE INDEX CONCURRENTLY idx_skills_is_active ON skills (is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE skills ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE skills SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON skills")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON skills FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    for name, ddl in _LIVE_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON skills")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE skills SET is_active = (archived_at IS NULL)")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LIVE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE skills DROP COLUMN IF EXISTS archived_at")
