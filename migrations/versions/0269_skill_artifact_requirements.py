"""Persist the artifact types each skill teaches.

Revision ID: 0269_skill_artifact_requirements
Revises: 0268_restore_main_authoring
Create Date: 2026-10-25
"""

from alembic import op
import sqlalchemy as sa

revision = "0269_skill_artifact_requirements"
down_revision = "0268_restore_main_authoring"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text("ALTER TABLE skills ADD COLUMN IF NOT EXISTS required_artifacts JSONB NOT NULL DEFAULT '[]'::jsonb")
    )


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN IF EXISTS required_artifacts"))
