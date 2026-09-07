"""Drop the inline ``@data`` block from stored A2MDX documents.

``example_data`` is the single seed for every ``{{/key}}`` path, so the parser no
longer accepts ``@data``. Rewrite the documents persisted while the directive was
part of the grammar: catalog rows in ``artifacts`` and unsaved authoring drafts in
``artifact_instances``.

Revision ID: 0214_a2mdx_single_data_source
Revises: 0213_byo_pricing_authorization
Create Date: 2026-09-06
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0214_a2mdx_single_data_source"
down_revision = "0213_byo_pricing_authorization"
branch_labels = None
depends_on = None


def strip_inline_data_block(source: str) -> str:
    """Remove the ``@data`` directive and its JSON body from an A2MDX document."""
    lines = source.split("\n")
    start = lines.index("@data")
    end = lines.index("@root", start)
    del lines[start:end]
    return "\n".join(lines)


def upgrade() -> None:
    bind = op.get_bind()

    catalog_rows = bind.execute(sa.text("SELECT id, mdx_source FROM artifacts WHERE mdx_source LIKE '%@data%'")).all()
    for row in catalog_rows:
        bind.execute(
            sa.text("UPDATE artifacts SET mdx_source = :source WHERE id = :id"),
            {"source": strip_inline_data_block(row.mdx_source), "id": row.id},
        )

    draft_rows = bind.execute(
        sa.text(
            """
            SELECT id, content->'mdx'->>'source' AS source
            FROM artifact_instances
            WHERE artifact_type = 'draft_artifact_renderer'
              AND content->'mdx'->>'source' LIKE '%@data%'
            """
        )
    ).all()
    for row in draft_rows:
        bind.execute(
            sa.text(
                """
                UPDATE artifact_instances
                SET content = jsonb_set(content, '{mdx,source}', to_jsonb(CAST(:source AS text)))
                WHERE id = :id
                """
            ),
            {"source": strip_inline_data_block(row.source), "id": row.id},
        )


def downgrade() -> None:
    # The removed block only duplicated example_data, so there is nothing to restore.
    pass


__all__ = [
    "revision",
    "down_revision",
    "branch_labels",
    "depends_on",
    "upgrade",
    "downgrade",
    "strip_inline_data_block",
]
