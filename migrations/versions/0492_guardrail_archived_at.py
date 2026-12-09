"""Expand: ``guardrails.archived_at`` becomes the guardrail catalog row's lifecycle column (CQ-093 stage c, DATA-5).

A catalog guardrail was live while ``is_active``; deleting a workspace guardrail cleared the flag and the tenant
bootstrap upsert set it again for a built-in. This expand step adds ``archived_at timestamptz`` (NULL = live),
backfills it from the flag, and installs a BEFORE INSERT OR UPDATE trigger that keeps ``is_active`` derived from it
for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The ``(available, is_active)`` index is rebuilt (concurrently) as ``available`` over the live rows
(``archived_at IS NULL``); with the trigger it is the same row set, so the old index and the plain ``is_active`` index
(a small catalog) are dropped here. A later contract revision drops ``is_active`` and the trigger.

Revision ID: 0492_guardrail_archived_at
Revises: 0490_kb_chunk_fingerprint_index
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0492_guardrail_archived_at"
down_revision = "0490_kb_chunk_fingerprint_index"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "guardrails_sync_archived_at"
_LIVE_AVAILABLE = (
    "idx_guardrails_live_available",
    "CREATE INDEX CONCURRENTLY idx_guardrails_live_available ON guardrails (available) WHERE archived_at IS NULL",
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_guardrails_available_active",
        "CREATE INDEX CONCURRENTLY idx_guardrails_available_active ON guardrails (available, is_active)",
    ),
    (
        "idx_guardrails_is_active",
        "CREATE INDEX CONCURRENTLY idx_guardrails_is_active ON guardrails (is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE guardrails ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE guardrails SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON guardrails")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON guardrails FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    create_index_concurrently(*_LIVE_AVAILABLE)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON guardrails")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE guardrails SET is_active = (archived_at IS NULL)")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    drop_index_concurrently(_LIVE_AVAILABLE[0])
    op.execute("ALTER TABLE guardrails DROP COLUMN IF EXISTS archived_at")
