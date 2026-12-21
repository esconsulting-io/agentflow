"""Expand: ``mention_types.archived_at`` becomes the mention type's lifecycle column (CQ-093 stage c, DATA-5).

A tenant mention type was live while ``is_active``; deleting one cleared the flag. This expand step adds
``archived_at timestamptz`` (NULL = live), backfills it from the flag, and installs a BEFORE INSERT OR UPDATE trigger
that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The one-live-row-per-key unique index is rebuilt (concurrently) on ``archived_at IS NULL``; with the trigger it is
the same row set the old ``is_active`` index covered, so the old index and the plain ``is_active`` index (a small
catalog) are dropped here. A later contract revision drops ``is_active`` and the trigger.

Revision ID: 0482_mention_type_archived_at
Revises: 0481_agent_mcp_server_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0482_mention_type_archived_at"
down_revision = "0481_agent_mcp_server_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "mention_types_sync_archived_at"
_LIVE_KEY = (
    "idx_mention_types_live_key",
    "CREATE UNIQUE INDEX CONCURRENTLY idx_mention_types_live_key ON mention_types (key) WHERE archived_at IS NULL",
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_mention_types_key",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_mention_types_key ON mention_types (key) WHERE is_active = true",
    ),
    (
        "idx_mention_types_is_active",
        "CREATE INDEX CONCURRENTLY idx_mention_types_is_active ON mention_types (is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE mention_types ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE mention_types SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON mention_types")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON mention_types "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    create_index_concurrently(*_LIVE_KEY)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON mention_types")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE mention_types SET is_active = (archived_at IS NULL)")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    drop_index_concurrently(_LIVE_KEY[0])
    op.execute("ALTER TABLE mention_types DROP COLUMN IF EXISTS archived_at")
