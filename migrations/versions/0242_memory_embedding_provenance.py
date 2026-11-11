"""Track the exact model that produced each archival-memory embedding.

Historical memory vectors do not carry enough information to prove which
tenant-resolved model produced them. Leave them unlabelled so the explicit
backfill re-embeds them instead of guessing based on vector width.

The provenance column remains nullable and deliberately has no vector/model
pair check constraint so old and new application versions can overlap during a
rolling deploy. New writers persist the exact model explicitly; historical
rows are re-embedded later by a throttled operational job.

Revision ID: 0242_memory_embedding_provenance
Revises: 0241_zero_priced_bindings
Create Date: 2026-09-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0242_memory_embedding_provenance"
down_revision = "0241_zero_priced_bindings"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "memories",
        sa.Column("content_embedding_model", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("memories", "content_embedding_model")
