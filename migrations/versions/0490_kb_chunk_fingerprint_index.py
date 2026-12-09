"""Index ``kb_documents (kb_id, kb_cache_fingerprint)`` so a KB's staleness check is an index-only DISTINCT."""

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0490_kb_chunk_fingerprint_index"
down_revision = "0489_kb_chunk_embedding_space_fill"
branch_labels = None
depends_on = None
# A new non-unique index.
backward_compatible = True


def upgrade() -> None:
    create_index_concurrently(
        "idx_kb_documents_kb_fingerprint",
        "CREATE INDEX CONCURRENTLY idx_kb_documents_kb_fingerprint ON kb_documents (kb_id, kb_cache_fingerprint)",
    )


def downgrade() -> None:
    drop_index_concurrently("idx_kb_documents_kb_fingerprint")
