"""Expand: ``artifacts.archived_at`` becomes the artifact type's lifecycle column (CQ-093, DATA-5).

An artifact type was live while ``is_active``; deleting one cleared the flag and upserting the same id set it again.
This expand step adds ``archived_at timestamptz`` (NULL = live), backfills it from the flag, and installs a BEFORE
INSERT OR UPDATE trigger that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The one-live-row-per-name unique index and the ``(available, is_active)`` index are rebuilt (concurrently) on
``archived_at IS NULL``. With the trigger they cover the same row sets the old ``is_active`` indexes covered, and no
``ON CONFLICT`` statement names them as an arbiter (the catalog upsert conflicts on ``id``), so the old indexes and the
plain ``is_active`` index are dropped here. ``available`` is a separate switch and stays. A later contract revision
drops ``is_active`` and the trigger.

Revision ID: 0496_artifact_archived_at
Revises: 0495_prompt_block_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0496_artifact_archived_at"
down_revision = "0495_prompt_block_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "artifacts_sync_archived_at"
# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_LIVE_INDEXES = (
    (
        "idx_artifacts_live_name",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_artifacts_live_name ON artifacts (name) WHERE archived_at IS NULL",
    ),
    (
        "idx_artifacts_available_live",
        "CREATE INDEX CONCURRENTLY idx_artifacts_available_live ON artifacts (available) WHERE archived_at IS NULL",
    ),
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_artifacts_active_name",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_artifacts_active_name ON artifacts (name) WHERE is_active = true",
    ),
    (
        "idx_artifacts_available_active",
        "CREATE INDEX CONCURRENTLY idx_artifacts_available_active ON artifacts (available, is_active)",
    ),
    (
        "idx_artifacts_is_active",
        "CREATE INDEX CONCURRENTLY idx_artifacts_is_active ON artifacts (is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE artifacts SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON artifacts")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON artifacts FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    for name, ddl in _LIVE_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON artifacts")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE artifacts SET is_active = (archived_at IS NULL)")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LIVE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE artifacts DROP COLUMN IF EXISTS archived_at")
