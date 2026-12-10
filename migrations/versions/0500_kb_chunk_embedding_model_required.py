"""Require ``kb_documents.embedding_model`` (CQ-098 contract step, part 2 of 2).

``0489_kb_chunk_embedding_space_fill`` filled every row that existed when it ran, and the writer sets the column on
every insert. A writer from a release before ``0488`` (v0.8.0 and older) that kept serving afterwards, during a
rolling deploy or on a self-hosted tenant upgrading from it, inserted rows without it; since
``0499_kb_chunk_embedding_model_fill_trigger`` such inserts are filled on write. So this revision:

1. Fills ``embedding_model`` on the rows such writers left NULL before the trigger existed, with the value ``0489``
   used (the KB's ``config->>'embedding_model'``) and its batched, resumable rewrite, repeated until no NULL is left.
   ``kb_cache_fingerprint`` is left alone, as the trigger leaves it (see ``0499``); NULL there only costs a rebuild.
2. Makes the column NOT NULL without a maintenance hold and without waiting for a stable release that sets it. Each
   statement commits on its own: the ``NOT VALID`` check is added under a brief lock, ``VALIDATE`` scans the table
   while writes continue, and ``SET NOT NULL`` then uses the validated check instead of a second scan under an
   exclusive lock.

Rows written before ``0133_require_kb_source_object_keys`` without a valid ``s3_key`` fail its ``NOT VALID`` check on
any ``UPDATE``, so the batched refill skips them and ``kb_unkeyed_chunks_v1.rewrite_unkeyed`` fills them in one
statement that suspends the check. The rows are kept.

The downgrade drops NOT NULL; the filled values are the ones ``0489`` defines, and its own downgrade clears them.
"""

from alembic import op
import sqlalchemy as sa

from migrations import backfill_v1, kb_unkeyed_chunks_v1

revision = "0500_kb_chunk_embedding_model_required"
down_revision = "0499_kb_chunk_embedding_model_fill_trigger"
branch_labels = None
depends_on = None
# A previous release that omits embedding_model on insert gets it from the 0499 trigger.
backward_compatible = True

_CHECK = "ck_kb_documents_embedding_model_present"


# A batch that returns fewer keys than its size ends a run_batched walk, and a row another transaction deletes
# mid-batch is not returned, so one concurrent chunk delete can end a pass early. Passes repeat until no NULL is left.
_MAX_PASSES = 5


def _nulls_left() -> bool:
    return bool(
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT 1 FROM kb_documents WHERE embedding_model IS NULL)"))
        .scalar()
    )


def upgrade() -> None:
    kb_unkeyed_chunks_v1.rewrite_unkeyed(
        "0500_kb_chunk_embedding_model_refill",
        set_sql="embedding_model = k.config->>'embedding_model'",
        needs_sql="d.embedding_model IS NULL AND k.config->>'embedding_model' IS NOT NULL",
    )
    for _ in range(_MAX_PASSES):
        backfill_v1.run_batched(
            "0500_kb_chunk_embedding_model_refill",
            """
            WITH batch AS (
                SELECT id FROM kb_documents
                WHERE id > :after AND embedding_model IS NULL
                  AND (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key)
                ORDER BY id
                LIMIT :batch_size
            )
            UPDATE kb_documents AS d
            SET embedding_model = k.config->>'embedding_model'
            FROM batch, knowledge_bases AS k
            WHERE d.id = batch.id AND k.id = d.kb_id
            RETURNING d.id
            """,
            start_after="",
        )
        if not _nulls_left():
            break
    # A NULL still left (a KB config without a model, or deletes on every pass) fails VALIDATE below, loudly; a rerun
    # resumes, since the check is only added when missing.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        exists = connection.execute(
            sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = 'kb_documents'::regclass"),
            {"name": _CHECK},
        ).scalar_one_or_none()
        if exists is None:
            op.execute(
                sa.text(
                    f"ALTER TABLE kb_documents ADD CONSTRAINT {_CHECK} CHECK (embedding_model IS NOT NULL) NOT VALID"
                )
            )
        op.execute(sa.text(f"ALTER TABLE kb_documents VALIDATE CONSTRAINT {_CHECK}"))
        op.execute(sa.text("ALTER TABLE kb_documents ALTER COLUMN embedding_model SET NOT NULL"))
        op.execute(sa.text(f"ALTER TABLE kb_documents DROP CONSTRAINT IF EXISTS {_CHECK}"))


def downgrade() -> None:
    op.alter_column("kb_documents", "embedding_model", existing_type=sa.Text(), nullable=True)
