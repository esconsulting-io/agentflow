"""Move view_slides assignments onto its successor, view_file.

Revision ID: 0348_view_slides_to_view_file
Revises: 0347_strip_icon_type_values
Create Date: 2026-11-16

``view_slides`` is replaced by ``view_file``, which shows slides, PDF pages and images and takes its place among
the knowledge-base capability tools. This runs before the service boots and syncs code tools, so the boot-time
prune of removed tools never sees an assignment that has not been carried over.

* The successor ``tools`` row is seeded by name when absent, with the retired row's tenant availability; the boot
  sync fills in its definition.
* Every ``agent_tools`` row of ``view_slides`` (system defaults, KB-capability rows with their
  ``_managed_by_kb_capability`` marker, and user choices, including explicit removals) is copied to ``view_file``
  with ``assignment_source``, ``is_active`` and ``config`` unchanged. An existing successor row is an explicit
  decision and wins. The ``view_slides`` assignments are then deleted, so none is left on the retired tool.

No ``tools`` row is deleted: ``agent_tools`` cascades from it, and the deactivated row keeps stored timelines'
labels and icons resolving.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0348_view_slides_to_view_file"
down_revision = "0347_strip_icon_type_values"
branch_labels = None
depends_on = None
backward_compatible = False

_RETIRED = "view_slides"
_SUCCESSOR = "view_file"


def upgrade() -> None:
    names = {"retired": _RETIRED, "successor": _SUCCESSOR}
    op.execute(
        sa.text(
            """
            INSERT INTO tools (id, name, source, available)
            SELECT gen_random_uuid(), :successor, 'system',
                   COALESCE((SELECT available FROM tools WHERE name = :retired AND source = 'system'), true)
            WHERE NOT EXISTS (SELECT 1 FROM tools WHERE name = :successor)
            """
        ).bindparams(**names)
    )
    op.execute(
        sa.text(
            """
            INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
            SELECT assignment.agent_id, successor.id, assignment.config, assignment.is_active,
                   assignment.assignment_source
            FROM agent_tools AS assignment
            JOIN tools AS retired ON retired.id = assignment.tool_id AND retired.name = :retired
            JOIN tools AS successor ON successor.name = :successor AND successor.source = 'system'
            ON CONFLICT (agent_id, tool_id) DO NOTHING
            """
        ).bindparams(**names)
    )
    op.execute(
        sa.text("DELETE FROM agent_tools WHERE tool_id IN (SELECT id FROM tools WHERE name = :retired)").bindparams(
            retired=_RETIRED
        )
    )


def downgrade() -> None:
    # The successor's assignments are valid only under the new code; the retired tool row was never removed.
    pass
