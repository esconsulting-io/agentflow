"""Pin kb_documents embedding to VECTOR(384) and add HNSW index.

Revision ID: 0002_kb_embedding_dimension
Revises: 0001_baseline_schema
Create Date: 2026-02-09

The baseline schema created the embedding column as VECTOR (no fixed
dimension), which prevents pgvector from building HNSW/IVFFlat indexes.
This migration pins the column to 384 dimensions (all-MiniLM-L6-v2
default) and creates an HNSW index for cosine similarity.
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_kb_embedding_dimension"
down_revision = "0001_baseline_schema"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE kb_documents ALTER COLUMN embedding TYPE vector(384);"))
    op.execute(
        sa.text("""
        CREATE INDEX IF NOT EXISTS idx_kb_documents_embedding_hnsw
        ON kb_documents
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
    """)
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_embedding_hnsw;"))
    op.execute(sa.text("ALTER TABLE kb_documents ALTER COLUMN embedding TYPE vector;"))
