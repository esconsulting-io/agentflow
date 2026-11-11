"""Increase embedding dimension from 384 to 1536 (OpenAI native).

Revision ID: 0012_embedding_1536
Revises: 0011_cached_results
Create Date: 2026-03-23

WARNING: Destructive — DELETEs all kb_documents rows because pgvector cannot
cast between dimensions in-place. Safe only in dev (no production data yet).
Rebuilds the column + HNSW index at 1536 dimensions to match
text-embedding-3-small native output.
"""

from alembic import op
import sqlalchemy as sa

revision = "0012_embedding_1536"
down_revision = "0011_cached_results"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("DELETE FROM kb_documents;"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_embedding_hnsw;"))
    op.execute(sa.text("ALTER TABLE kb_documents ALTER COLUMN embedding TYPE vector(1536);"))
    op.execute(
        sa.text("""
        CREATE INDEX idx_kb_documents_embedding_hnsw
        ON kb_documents
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
    """)
    )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM kb_documents;"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_embedding_hnsw;"))
    op.execute(sa.text("ALTER TABLE kb_documents ALTER COLUMN embedding TYPE vector(384);"))
    op.execute(
        sa.text("""
        CREATE INDEX idx_kb_documents_embedding_hnsw
        ON kb_documents
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
    """)
    )
