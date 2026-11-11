"""Idempotently ensure ``knowledge_bases.enrichment_completed_at`` exists.

The column is referenced by ``KnowledgeBaseModel`` but can be missing
from databases whose ``alembic_version`` is past 0036 yet whose schema
never received the column-add (e.g. an alembic stamp that bypassed the
upgrade). The KB list endpoint then fails with ``UndefinedColumnError``.
This migration adds the column only if missing, so it is a no-op on
databases where 0036 ran cleanly.

Revision ID: 0042_repair_kb_enrichment_completed_at
Revises: 0041_user_budget_config
Create Date: 2026-04-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0042_repair_kb_enrichment_completed_at"
down_revision = "0041_user_budget_config"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text("ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS enrichment_completed_at TIMESTAMP WITH TIME ZONE")
    )


def downgrade() -> None:
    # No-op: dropping the column on databases where 0036 actually applied
    # would re-introduce the same drift this migration repairs. The
    # forward path is idempotent; the reverse is intentionally inert.
    pass
