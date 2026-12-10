"""Expand, data: backfill ``conversations.archived_at`` and keep ``is_active`` derived from it (ES-1021, DATA-5).

Conversations archived before this release (``is_active = false``) are stamped with their ``updated_at``, the closest
record of when they were archived. ``conversations`` is a hot table, so every rewrite runs through
:func:`migrations.backfill_v1.run_batched`: keyset batches by ``id``, each committed on its own; the predicate skips
rows already stamped, so a rerun resumes where the committed batches stopped.

Then a BEFORE INSERT OR UPDATE trigger keeps ``is_active`` derived from ``archived_at`` for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

``conversations`` is updated on every message part, so the trigger fires on UPDATE only when the statement sets
``is_active`` or ``archived_at``; any other update leaves both columns as they were, and they already agree. A
conversation the previous release archives while the first pass runs is caught by a second pass after the trigger is
in place. The contract revision drops ``is_active`` and the trigger.

The downgrade drops the trigger first, so clearing ``archived_at`` leaves ``is_active`` (kept current by the trigger
until then) as the record of which conversations are archived.

Revision ID: 0503_conversation_archived_at_fill
Revises: 0502_conversation_archived_at
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

from migrations import backfill_v1

revision = "0503_conversation_archived_at_fill"
down_revision = "0502_conversation_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "conversations_sync_archived_at"


def _stamp_archived(name: str) -> None:
    backfill_v1.run_batched(
        name,
        "WITH batch AS ("
        " SELECT id FROM conversations WHERE id > :after AND archived_at IS NULL AND NOT is_active"
        " ORDER BY id LIMIT :batch_size"
        ") UPDATE conversations c SET archived_at = c.updated_at FROM batch WHERE c.id = batch.id RETURNING c.id",
        start_after="",
    )


def upgrade() -> None:
    _stamp_archived("0503_conversation_archived_at_fill")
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
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON conversations")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE OF is_active, archived_at ON conversations "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    _stamp_archived("0503_conversation_archived_at_catch_up")


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON conversations")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    backfill_v1.run_batched(
        "0503_conversation_archived_at_clear",
        "WITH batch AS ("
        " SELECT id FROM conversations WHERE id > :after AND archived_at IS NOT NULL ORDER BY id LIMIT :batch_size"
        ") UPDATE conversations c SET archived_at = NULL FROM batch WHERE c.id = batch.id RETURNING c.id",
        start_after="",
    )
