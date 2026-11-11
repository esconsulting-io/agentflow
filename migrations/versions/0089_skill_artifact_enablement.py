"""Add skill and artifact catalog enablement.

Revision ID: 0089_skill_artifact_enablement
Revises: 0088_memory_rows
Create Date: 2026-06-08
"""

from __future__ import annotations

from alembic import op

revision = "0089_skill_artifact_enablement"
down_revision = "0088_memory_rows"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("ALTER TABLE skills ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT true")
    op.execute("ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT true")
    op.execute("CREATE INDEX IF NOT EXISTS idx_skills_enabled_active ON skills (enabled, is_active)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_enabled_active ON artifacts (enabled, is_active)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_artifacts_enabled_active")
    op.execute("DROP INDEX IF EXISTS idx_skills_enabled_active")
    op.execute("ALTER TABLE artifacts DROP COLUMN IF EXISTS enabled")
    op.execute("ALTER TABLE skills DROP COLUMN IF EXISTS enabled")
