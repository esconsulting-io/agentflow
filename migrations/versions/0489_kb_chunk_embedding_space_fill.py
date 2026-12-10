"""Fill ``kb_documents.embedding_model`` from the KB's config and ``kb_cache_fingerprint`` from the chunk metadata.

``knowledge_bases.config`` has carried an exact ``embedding_model`` since ``0367_kb_exact_settings``. A chunk written
before a model change and not yet rebuilt takes its KB's current model, which is what search compared it against
until now; its stale fingerprint still sends the KB to a rebuild.
Each column is filled only where it is still NULL, so a value an already-deployed writer stored is kept.

The rewrite runs through ``backfill_v1.run_batched``: it walks ``kb_documents`` in id order and commits every batch of
1,000 on its own, so it never holds row locks or builds WAL for the whole table in one transaction, and a rerun
continues after the last committed batch.

Rows written before ``0133_require_kb_source_object_keys`` without a valid ``s3_key`` fail its ``NOT VALID`` check on
any ``UPDATE``, so the batched walk skips them and ``kb_unkeyed_chunks_v1.rewrite_unkeyed`` fills them in one statement
that suspends the check. The rows are kept.
"""

from migrations import backfill_v1, kb_unkeyed_chunks_v1

revision = "0489_kb_chunk_embedding_space_fill"
down_revision = "0488_kb_chunk_embedding_space"
branch_labels = None
depends_on = None
# Fills columns the previous release neither reads nor writes.
backward_compatible = True


def upgrade() -> None:
    kb_unkeyed_chunks_v1.rewrite_unkeyed(
        "0489_kb_chunk_embedding_space_fill",
        set_sql=(
            "embedding_model = COALESCE(d.embedding_model, k.config->>'embedding_model'), "
            "kb_cache_fingerprint = COALESCE(d.kb_cache_fingerprint, d.chunk_metadata->>'kb_cache_fingerprint')"
        ),
        needs_sql=(
            "(d.embedding_model IS NULL AND k.config->>'embedding_model' IS NOT NULL) "
            "OR (d.kb_cache_fingerprint IS NULL AND d.chunk_metadata->>'kb_cache_fingerprint' IS NOT NULL)"
        ),
    )
    backfill_v1.run_batched(
        "0489_kb_chunk_embedding_space_fill",
        """
        WITH batch AS (
            SELECT id FROM kb_documents
            WHERE id > :after AND (embedding_model IS NULL OR kb_cache_fingerprint IS NULL)
              AND (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key)
            ORDER BY id
            LIMIT :batch_size
        )
        UPDATE kb_documents AS d
        SET embedding_model = COALESCE(d.embedding_model, k.config->>'embedding_model'),
            kb_cache_fingerprint = COALESCE(d.kb_cache_fingerprint, d.chunk_metadata->>'kb_cache_fingerprint')
        FROM batch, knowledge_bases AS k
        WHERE d.id = batch.id AND k.id = d.kb_id
        RETURNING d.id
        """,
        start_after="",
    )


def downgrade() -> None:
    # The values are still derivable from knowledge_bases.config and chunk_metadata.
    kb_unkeyed_chunks_v1.rewrite_unkeyed(
        "0489_kb_chunk_embedding_space_clear",
        set_sql="embedding_model = NULL, kb_cache_fingerprint = NULL",
        needs_sql="d.embedding_model IS NOT NULL OR d.kb_cache_fingerprint IS NOT NULL",
    )
    backfill_v1.run_batched(
        "0489_kb_chunk_embedding_space_clear",
        """
        WITH batch AS (
            SELECT id FROM kb_documents
            WHERE id > :after AND (embedding_model IS NOT NULL OR kb_cache_fingerprint IS NOT NULL)
              AND (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key)
            ORDER BY id
            LIMIT :batch_size
        )
        UPDATE kb_documents AS d SET embedding_model = NULL, kb_cache_fingerprint = NULL
        FROM batch WHERE d.id = batch.id
        RETURNING d.id
        """,
        start_after="",
    )
