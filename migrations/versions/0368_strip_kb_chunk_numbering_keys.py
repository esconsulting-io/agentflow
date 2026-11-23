"""Strip the KB-side chunk numbering and document-uuid keys from ``kb_documents.chunk_metadata``.

Chunk identity lives in the ``id``, ``document_id``, ``chunk_index`` and ``source_file`` columns, which pgvector
assigns. Full builds used to also stamp three metadata keys that no code reads any more:

- ``kb_chunk_index``: a KB-wide position across every chunk of one build.
- ``total_kb_chunks``: that build's chunk count, stale after the next incremental add.
- ``document_uuid``: the document segment of the chunk id, which the id column already holds.

The upgrade removes those keys from every chunk that carries one; every other metadata value, the chunk ids and
the identity columns are left as stored, so citations and chunk links keep resolving. The statement matches only
rows that still carry a key, so re-running it changes nothing.

``backward_compatible = False``: the previous release stamps these keys on every chunk of a full build, so a build
it runs after this revision would store keys that this release surfaces as user metadata fields.

Revision ID: 0368_strip_kb_chunk_numbering_keys
Revises: 0367_kb_exact_settings
Create Date: 2026-11-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0368_strip_kb_chunk_numbering_keys"
down_revision = "0367_kb_exact_settings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE kb_documents
            SET chunk_metadata = chunk_metadata - 'kb_chunk_index' - 'total_kb_chunks' - 'document_uuid'
            WHERE jsonb_typeof(chunk_metadata) = 'object'
              AND chunk_metadata ?| ARRAY['kb_chunk_index', 'total_kb_chunks', 'document_uuid']
            """
        )
    )


def downgrade() -> None:
    # The stripped keys are not reconstructed; the previous release reads chunk_index from its column.
    pass
