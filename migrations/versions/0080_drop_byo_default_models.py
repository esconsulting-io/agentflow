"""Drop BYO default model routing map.

Revision ID: 0080_drop_byo_default_models
Revises:
    0079_usage_cost_controls_hardening
    0080_merge_artifact_0079_heads
Create Date: 2026-06-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0080_drop_byo_default_models"
down_revision = (
    "0079_usage_cost_controls_hardening",
    "0080_merge_artifact_0079_heads",
)
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE llm_configurations DROP COLUMN IF EXISTS default_models"))


def downgrade() -> None:
    op.add_column(
        "llm_configurations",
        sa.Column("default_models", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
