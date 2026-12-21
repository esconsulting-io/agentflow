"""Add embedding_dim column to kb_documents and backfill from existing vectors.

Rationale: Swapping a KB's embedding model today produces a cryptic pgvector
error (``expected N dimensions, not M``) because the column type is fixed
per-tenant at migration 0002. Persisting the dim per-row gives the app
layer a cheap way to detect a mismatch earlier and raise a typed error
with actionable guidance, instead of forwarding pgvector's low-level
message up through the stack.

Forward-compatible for a future per-KB-dim schema; today all rows in a
tenant share a single column dim.

Revision ID: 0026_kb_embedding_dim_column
Revises: 0025_unify_resources
Create Date: 2026-04-22
"""

from alembic import op
import sqlalchemy as sa

revision = "0026_kb_embedding_dim_column"
down_revision = "0025_unify_resources"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE kb_documents ADD COLUMN IF NOT EXISTS embedding_dim INTEGER;"))
    # Backfill from existing vectors. ``vector_dims`` ships with pgvector
    # 0.4.0+; supported environments run 0.5+ so this is safe. Rows with no
    # embedding stay NULL and are unaffected.
    op.execute(
        sa.text(
            "UPDATE kb_documents SET embedding_dim = vector_dims(embedding) "
            "WHERE embedding IS NOT NULL AND embedding_dim IS NULL;"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE kb_documents DROP COLUMN IF EXISTS embedding_dim;"))
