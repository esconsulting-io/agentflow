"""Mark existing website KBs for a safe rebuild with the canonical HTML extractor.

Revision ID: 0129_mark_website_kbs_for_html_reindex
Revises: 0128_canonical_ui_icon_keys
Create Date: 2026-07-13
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0129_mark_website_kbs_for_html_reindex"
down_revision = "0128_canonical_ui_icon_keys"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # This migration runs once per tenant database. It only marks the source
    # state; the refresh endpoint performs the tenant-scoped crawl and swaps
    # the index in one transaction after a complete rebuild succeeds.
    op.execute(
        sa.text(
            """
            UPDATE knowledge_bases
            SET config = jsonb_set(
                jsonb_set(
                    COALESCE(config, '{}'::jsonb),
                    '{source_config}',
                    jsonb_set(
                        COALESCE(config->'source_config', '{}'::jsonb),
                        '{needs_reindex}',
                        'true'::jsonb,
                        true
                    ),
                    true
                ),
                '{source_config,website}',
                jsonb_set(
                    COALESCE(config->'source_config'->'website', '{}'::jsonb),
                    '{needs_refresh}',
                    'true'::jsonb,
                    true
                ),
                true
            )
            WHERE config->>'source_type' = 'website'
              AND (config->'source_config' IS NULL OR jsonb_typeof(config->'source_config') = 'object')
              AND (config->'source_config'->'website' IS NULL
                   OR jsonb_typeof(config->'source_config'->'website') = 'object')
            """
        )
    )


def downgrade() -> None:
    # The flags are mutable operational state. Removing them on downgrade
    # could make an old parser serve the polluted index again.
    pass
