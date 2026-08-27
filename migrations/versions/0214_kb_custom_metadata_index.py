"""Index legacy nested custom metadata used by KB filters.

Revision ID: 0214_kb_custom_metadata_index
Revises: 0213_byo_pricing_authorization
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0214_kb_custom_metadata_index"
down_revision = "0213_byo_pricing_authorization"
branch_labels = None
depends_on = None

_INDEX_NAME = "idx_kb_documents_custom_meta"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX_NAME} "
                "ON kb_documents USING GIN ((chunk_metadata->'custom'))"
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}"))
