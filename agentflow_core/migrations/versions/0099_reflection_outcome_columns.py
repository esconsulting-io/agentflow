"""Promote reflection flagged-message outcomes onto queryable columns.

Reflection (self-critique) outcomes lived only inside
``conversation_parts.extra_metadata`` JSON, so "which final answers were
shipped despite being flagged inadequate" required a JSON scan. This adds
two durable columns on the assistant text row plus a partial index so the
force-shipped-inadequate set is a cheap lookup.

Revision ID: 0099_reflection_outcome_columns
Revises: 0098_mcp_oauth_support
Create Date: 2026-06-14
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0099_reflection_outcome_columns"
down_revision = "0098_mcp_oauth_support"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "conversation_parts",
        sa.Column("reflection_forced_final", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "conversation_parts",
        sa.Column("reflection_rejected_count", sa.Integer(), nullable=True),
    )
    op.create_index(
        "idx_cp_reflection_forced_final",
        "conversation_parts",
        ["conversation_id", "seq"],
        postgresql_where=sa.text("reflection_forced_final IS TRUE"),
    )


def downgrade() -> None:
    op.drop_index("idx_cp_reflection_forced_final", table_name="conversation_parts")
    op.drop_column("conversation_parts", "reflection_rejected_count")
    op.drop_column("conversation_parts", "reflection_forced_final")
