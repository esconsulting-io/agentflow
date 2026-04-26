"""Re-run the ``conversations.source_id`` backfill on the correct JSON path.

``0034_conversation_origin_columns`` backfilled ``source_id`` from
``extra_metadata->'source_ref'->>'instance_uuid'``. The journey webhook
writer (``app/endpoints/journey_webhook.py``) actually stores
``instance_uuid`` as a **top-level** key on ``extra_metadata`` —
``source_ref`` is a separate, config-provided dict whose schema carries
``playbookUuid``. The original backfill matched no rows, leaving every
journey-sourced conversation with a NULL ``source_id``.

Re-run the backfill on ``extra_metadata->>'instance_uuid'``, gated on
``source_id IS NULL`` so any rows that picked up a value via the live
writer path between 0034 and 0035 are left alone.

Revision ID: 0035_conversation_source_id_backfill
Revises: 0034_conversation_origin_columns
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op

revision = "0035_conversation_source_id_backfill"
down_revision = "0034_conversation_origin_columns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE conversations
        SET source_id = extra_metadata->>'instance_uuid'
        WHERE source_id IS NULL
          AND extra_metadata IS NOT NULL
          AND extra_metadata->>'instance_uuid' IS NOT NULL
        """
    )


def downgrade() -> None:
    # Backfill-only migration; no schema change to reverse. Leaving
    # ``source_id`` populated is the correct shape regardless of revision.
    pass
