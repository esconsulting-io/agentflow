"""Add ``enrichment_completed_at`` timestamp to ``knowledge_bases``.

Records when chunk-level enrichment finished for a KB so API consumers can
distinguish "KB metadata exists, no chunks" from "KB built, chunks enriched".
The column is nullable; rows that haven't finished an enrichment pass stay
NULL. No backfill is needed — existing KBs are treated as "not yet enriched
under the new lifecycle" and will set the timestamp on their next successful
build.

Revision ID: 0036_kb_enrichment_completed_at
Revises: 0035_conversation_source_id_backfill
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0036_kb_enrichment_completed_at"
down_revision = "0035_conversation_source_id_backfill"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column("enrichment_completed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("knowledge_bases", "enrichment_completed_at")
