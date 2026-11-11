"""Add lightweight source provenance and optional expiry to memory rows.

Revision ID: 0153_memory_source_and_valid_until
Revises: 0152_tenant_enabled_llm_models
Create Date: 2026-07-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0153_memory_source_and_valid_until"
down_revision = "0152_tenant_enabled_llm_models"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("memories", sa.Column("source_conversation_id", sa.String(length=255), nullable=True))
    op.add_column("memories", sa.Column("valid_until", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("memories", "valid_until")
    op.drop_column("memories", "source_conversation_id")
