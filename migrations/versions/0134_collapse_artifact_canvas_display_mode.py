"""Collapse artifact canvas display mode into panel.

Revision ID: 0134_collapse_artifact_canvas_display_mode
Revises: 0133_require_kb_source_object_keys
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0134_collapse_artifact_canvas_display_mode"
down_revision = "0133_require_kb_source_object_keys"
branch_labels = None
depends_on = None
backward_compatible = False

CONSTRAINT_NAME = "check_artifacts_display_mode"


def upgrade() -> None:
    op.execute(sa.text("UPDATE artifacts SET display_mode = 'panel' WHERE display_mode = 'canvas'"))
    op.create_check_constraint(
        CONSTRAINT_NAME,
        "artifacts",
        "display_mode IN ('panel', 'inline')",
    )


def downgrade() -> None:
    raise RuntimeError(
        "Migration 0134 collapsed canvas display modes into panel and cannot be safely reversed. "
        "Restore from a database backup if this data migration must be undone."
    )
