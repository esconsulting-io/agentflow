"""Alembic owns the ``kb_documents`` source-order index; drop the per-row dimension and three unused tracking columns.

Every stored chunk vector is ``vector(1536)``: a narrower model's vector is zero-extended to that width when it is
written, so the per-row ``embedding_dim`` describes nothing a reader needs. ``file_modified_at``, ``s3_etag`` and
``uploaded_by_user_id`` have no writer. The upgrade drops all four.

``idx_kb_documents_src_idx`` on ``(kb_id, source_file, chunk_index)`` serves source-filtered chunk pages, source
listings and custody checks. Chunk publication used to create it at runtime, so most tenant databases already have
it. The upgrade builds it ``CONCURRENTLY`` inside an autocommit block: a plain ``CREATE INDEX`` holds SHARE on
``kb_documents`` for the whole build and blocks every chunk write of the tenant, while a concurrent build lets
publication continue. ``IF NOT EXISTS`` keeps an existing valid index; an invalid one left by an interrupted
concurrent build is dropped first so it is rebuilt.

Irreversible: the dropped values are discarded. The downgrade restores the columns, recomputes ``embedding_dim`` as
the stored vector width (which is 1536 for a vector this release zero-extended) and leaves the tracking columns NULL.

``backward_compatible = False``: the previous release writes ``embedding_dim`` and reads ``file_modified_at`` and
``s3_etag``.

Revision ID: 0365_kb_documents_fixed_schema
Revises: 0364_reasoning_effort_proposals_and_receipts
Create Date: 2026-11-22
"""

from alembic import op
import sqlalchemy as sa

revision = "0365_kb_documents_fixed_schema"
down_revision = "0364_reasoning_effort_proposals_and_receipts"
branch_labels = None
depends_on = None
backward_compatible = False

_SOURCE_INDEX = "idx_kb_documents_src_idx"


def upgrade() -> None:
    op.execute(
        sa.text(
            "ALTER TABLE kb_documents DROP COLUMN embedding_dim, DROP COLUMN file_modified_at, "
            "DROP COLUMN s3_etag, DROP COLUMN uploaded_by_user_id"
        )
    )
    with op.get_context().autocommit_block():
        valid = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND c.relname = :name"
                ),
                {"name": _SOURCE_INDEX},
            )
            .scalar_one_or_none()
        )
        if valid is False:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY {_SOURCE_INDEX}"))
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_SOURCE_INDEX} "
                "ON kb_documents (kb_id, source_file, chunk_index)"
            )
        )


def downgrade() -> None:
    op.add_column("kb_documents", sa.Column("embedding_dim", sa.Integer(), nullable=True))
    op.add_column("kb_documents", sa.Column("file_modified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("kb_documents", sa.Column("s3_etag", sa.String(255), nullable=True))
    op.add_column("kb_documents", sa.Column("uploaded_by_user_id", sa.String(255), nullable=True))
    op.execute(sa.text("UPDATE kb_documents SET embedding_dim = vector_dims(embedding) WHERE embedding IS NOT NULL"))
