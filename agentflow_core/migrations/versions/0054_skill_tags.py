"""Add tags column to the skills catalog.

Tags are kebab-case labels (matching the skill-name regex) that the
frontend uses to filter and group skills. Stored as a JSONB array so the
shape mirrors ``prompt_blocks.tags`` introduced in 0046.

Revision ID: 0054_skill_tags
Revises: 0053_replay_version_and_run_idempotency
Create Date: 2026-05-03
"""

from alembic import op
import sqlalchemy as sa

revision = "0054_skill_tags"
down_revision = "0053_replay_version_and_run_idempotency"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_skills_tags ON skills USING GIN (tags)"))


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_skills_tags"))
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN IF EXISTS tags"))
