"""Add a content embedding vector + HNSW index to memories for hybrid recall.

Archival memory recall blends a semantic (pgvector cosine) branch with the
existing FTS branch. The vector lives on the ``memories`` table itself so the
write path can embed synchronously and keep memory's strong read-your-writes
consistency, rather than mirroring rows into the KB store.

The column is pinned to the default embedder dimension
(``framework.knowledge.constants.DEFAULT_EMBEDDING_DIMENSION`` = 1536) and the
HNSW index mirrors the KB pgvector params (m=24, ef_construction=200,
vector_cosine_ops). Only ``kind='archival'`` rows are embedded; ``kind='core'``
rows are always-injected and never searched, so their embedding stays NULL.
Existing archival rows are backfilled out-of-band by
``scripts/backfill_memory_embeddings.py`` (embedding needs LLM API calls +
tenant context, which a schema migration cannot perform).
"""

from alembic import op

revision = "0108_memory_archival_embedding"
down_revision = "0107_openrouter_llm_provider_constraint"
branch_labels = None
depends_on = None
backward_compatible = False

_EMBEDDING_DIM = 1536


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(f"ALTER TABLE memories ADD COLUMN content_embedding vector({_EMBEDDING_DIM})")
    op.execute(
        "CREATE INDEX idx_memories_content_embedding_hnsw "
        "ON memories USING hnsw (content_embedding vector_cosine_ops) "
        "WITH (m = 24, ef_construction = 200)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_memories_content_embedding_hnsw")
    op.execute("ALTER TABLE memories DROP COLUMN IF EXISTS content_embedding")
