"""Hide legacy website-source rows that never published an index.

Revision ID: 0154_hide_unpublished_website_sources
Revises: 0153_memory_source_and_valid_until
Create Date: 2026-07-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0154_hide_unpublished_website_sources"
down_revision = "0153_memory_source_and_valid_until"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Older background URL creation made the catalog row active before the
    # crawl completed. Hide only rows with no published chunks. A failed
    # refresh keeps its prior chunks and therefore remains active/searchable.
    op.execute(
        sa.text(
            """
            UPDATE knowledge_bases AS kb
            SET config = jsonb_set(
                    COALESCE(kb.config, '{}'::jsonb),
                    '{source_config}',
                    COALESCE(kb.config->'source_config', '{}'::jsonb)
                    || jsonb_build_object(
                        'website',
                        COALESCE(kb.config->'source_config'->'website', '{}'::jsonb)
                        || jsonb_build_object('processing_status', 'cleanup_pending')
                    ),
                    true
                ),
                is_active = false,
                updated_at = CURRENT_TIMESTAMP
            WHERE kb.is_active = true
              AND kb.config->>'source_type' = 'website'
              AND NOT EXISTS (
                  SELECT 1
                  FROM kb_documents AS document
                  WHERE document.kb_id = kb.id
              )
            """
        )
    )


def downgrade() -> None:
    # Publication cannot be inferred on downgrade. Reactivating rows with no
    # searchable index would restore the invalid catalog state.
    pass
