"""Add expires_at column to cached_results for TTL support.

Revision ID: 0013_cached_results_ttl
Revises: 0012_embedding_1536
Create Date: 2026-03-24
"""

from alembic import op
import sqlalchemy as sa

revision = "0013_cached_results_ttl"
down_revision = "0012_embedding_1536"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "cached_results",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "idx_cached_results_expires_at",
        "cached_results",
        ["expires_at"],
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_cached_results_expires_at")
    op.drop_column("cached_results", "expires_at")
