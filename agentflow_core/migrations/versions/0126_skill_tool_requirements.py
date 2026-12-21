"""Persist tool requirements for code-shipped skills.

Revision ID: 0126_skill_tool_requirements
Revises: 0125_drop_user_tool_settings
Create Date: 2026-07-11
"""

from alembic import op
import sqlalchemy as sa

revision = "0126_skill_tool_requirements"
down_revision = "0125_drop_user_tool_settings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills ADD COLUMN IF NOT EXISTS required_tools JSONB NOT NULL DEFAULT '[]'::jsonb"))
    op.execute(
        sa.text("ALTER TABLE skills ADD COLUMN IF NOT EXISTS required_any_tools JSONB NOT NULL DEFAULT '[]'::jsonb")
    )


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN IF EXISTS required_any_tools"))
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN IF EXISTS required_tools"))
