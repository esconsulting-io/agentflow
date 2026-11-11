"""Drop the ``skills.required_any_tools`` column.

The skill tool-requirements contract collapses from two frontmatter fields
(``required_tools`` = all-required, ``requires_any_tools`` = at-least-one) into a
single ``required_tools`` list whose tools are always all required. The
``required_any_tools`` JSONB column is no longer read or written anywhere, so it
is dropped. No data migration: the product is not in production.

Revision ID: 0143_drop_skill_required_any_tools
Revises: 0142_migrate_custom_artifact_contract
Create Date: 2026-07-17
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0143_drop_skill_required_any_tools"
down_revision = "0142_migrate_custom_artifact_contract"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN IF EXISTS required_any_tools"))


def downgrade() -> None:
    op.execute(
        sa.text("ALTER TABLE skills ADD COLUMN IF NOT EXISTS required_any_tools JSONB NOT NULL DEFAULT '[]'::jsonb")
    )
