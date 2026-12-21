"""Add cached_results table for durable tool result storage.

Revision ID: 0011_cached_results
Revises: 0010_exec_request_response
Create Date: 2026-03-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0011_cached_results"
down_revision = "0010_exec_request_response"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "cached_results",
        sa.Column("cache_id", sa.String(20), primary_key=True),
        sa.Column("conversation_id", sa.String(255), nullable=False),
        sa.Column("data", JSONB, nullable=False),
        sa.Column("items_key", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("idx_cached_results_conversation", "cached_results", ["conversation_id"])


def downgrade() -> None:
    op.drop_index("idx_cached_results_conversation")
    op.drop_table("cached_results")
