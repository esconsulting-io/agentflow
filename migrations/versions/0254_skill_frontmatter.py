"""Preserve portable skill metadata and uninterpreted vendor fields.

Revision ID: 0254_skill_frontmatter
Revises: 0253_historical_exclusions
"""

from alembic import op

revision = "0254_skill_frontmatter"
down_revision = "0253_historical_exclusions"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("ALTER TABLE skills ADD COLUMN IF NOT EXISTS frontmatter JSONB NOT NULL DEFAULT '{}'::jsonb")
    op.execute("""
        DO $$ BEGIN
            ALTER TABLE skills ADD CONSTRAINT ck_skills_frontmatter_object
                CHECK (jsonb_typeof(frontmatter) = 'object');
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$;
    """)


def downgrade() -> None:
    # Retain imported metadata on application rollback; dropping it loses user data.
    pass
