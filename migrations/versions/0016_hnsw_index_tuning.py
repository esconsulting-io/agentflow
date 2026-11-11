"""Rebuild HNSW index with tuned parameters for 1536-dim vectors.

Revision ID: 0016_hnsw_index_tuning
Revises: 0015_system_context_part_type
Create Date: 2026-04-02

Migration 0012 created the HNSW index with pgvector defaults (m=16,
ef_construction=64). For 1536-dimension embeddings, higher connectivity
(m=24) and build quality (ef_construction=200) yield +8-15% recall@10
with negligible query latency increase. Aligns the persisted index with
the runtime parameters in pgvector_db.py.

Also drops any stale IVFFlat indexes on additional vector field columns
(created by prior runtime bootstraps) since the runtime now creates HNSW
indexes for those fields too.
"""

from alembic import op
import sqlalchemy as sa

revision = "0016_hnsw_index_tuning"
down_revision = "0015_system_context_part_type"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Rebuild primary embedding index with tuned params
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_embedding_hnsw;"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_emb_hnsw;"))
    op.execute(
        sa.text("""
        CREATE INDEX idx_kb_documents_emb_hnsw
        ON kb_documents
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 24, ef_construction = 200);
    """)
    )

    # Drop stale IVFFlat indexes on additional vector field columns.
    # Runtime now creates HNSW indexes (idx_*_hnsw) for these fields.
    op.execute(
        sa.text("""
        DO $$
        DECLARE idx_name text;
        BEGIN
            FOR idx_name IN
                SELECT indexname FROM pg_indexes
                WHERE tablename = 'kb_documents'
                  AND indexname LIKE 'idx_kb_documents_%_ivf'
            LOOP
                EXECUTE 'DROP INDEX IF EXISTS ' || idx_name;
            END LOOP;
        END $$;
    """)
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_emb_hnsw;"))
    op.execute(
        sa.text("""
        CREATE INDEX idx_kb_documents_emb_hnsw
        ON kb_documents
        USING hnsw (embedding vector_cosine_ops)
        WITH (m = 16, ef_construction = 64);
    """)
    )
