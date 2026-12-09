"""Expand: ``prompt_blocks.archived_at`` becomes the prompt block's lifecycle column (CQ-093, DATA-5).

A prompt block (shared or agent-owned) was live while ``is_active``; deleting one, resetting an agent-owned shadow, or
retiring one in an Agent Lab rollback cleared the flag. This expand step adds ``archived_at timestamptz``
(NULL = live), backfills it from the flag, and installs a BEFORE INSERT OR UPDATE trigger that keeps ``is_active``
derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The two one-live-row-per-name unique indexes and the ``(available, is_active)`` index are rebuilt (concurrently) on
``archived_at IS NULL``. With the trigger they cover the same row sets the old ``is_active`` indexes covered, and no
``ON CONFLICT`` statement names them as an arbiter, so the old indexes are dropped here. ``available`` is a separate
switch and stays. A later contract revision drops ``is_active`` and the trigger.

Revision ID: 0495_prompt_block_archived_at
Revises: 0494_slack_user_link_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0495_prompt_block_archived_at"
down_revision = "0494_slack_user_link_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "prompt_blocks_sync_archived_at"
# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_LIVE_INDEXES = (
    (
        "uq_prompt_blocks_live_shared_name",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_prompt_blocks_live_shared_name ON prompt_blocks (name) "
        "WHERE archived_at IS NULL AND owner_agent_id IS NULL",
    ),
    (
        "uq_prompt_blocks_live_owner_name",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_prompt_blocks_live_owner_name ON prompt_blocks (owner_agent_id, name) "
        "WHERE archived_at IS NULL AND owner_agent_id IS NOT NULL",
    ),
    (
        "idx_prompt_blocks_available_live",
        "CREATE INDEX CONCURRENTLY idx_prompt_blocks_available_live ON prompt_blocks (available) "
        "WHERE archived_at IS NULL",
    ),
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "uq_prompt_blocks_active_shared_name",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_prompt_blocks_active_shared_name ON prompt_blocks (name) "
        "WHERE is_active IS TRUE AND owner_agent_id IS NULL",
    ),
    (
        "uq_prompt_blocks_active_owner_name",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_prompt_blocks_active_owner_name ON prompt_blocks (owner_agent_id, name) "
        "WHERE is_active IS TRUE AND owner_agent_id IS NOT NULL",
    ),
    (
        "idx_prompt_blocks_available_active",
        "CREATE INDEX CONCURRENTLY idx_prompt_blocks_available_active ON prompt_blocks (available, is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE prompt_blocks ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE prompt_blocks SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON prompt_blocks")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON prompt_blocks "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    for name, ddl in _LIVE_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON prompt_blocks")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE prompt_blocks SET is_active = (archived_at IS NULL)")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LIVE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE prompt_blocks DROP COLUMN IF EXISTS archived_at")
