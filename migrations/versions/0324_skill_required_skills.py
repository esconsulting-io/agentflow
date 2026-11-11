"""Persist the skills each skill requires.

A skill's ``required_skills`` was previously descriptive frontmatter with no
effect. It is now a dedicated column, so a row that carried a valid list in
frontmatter has it moved into the column; an invalid value is dropped because
the dedicated-field contract rejects it in frontmatter.

Revision ID: 0324_skill_required_skills
Revises: 0323_topic_collection_cycles
Create Date: 2026-11-08
"""

from alembic import op
import sqlalchemy as sa

revision = "0324_skill_required_skills"
down_revision = "0323_topic_collection_cycles"
branch_labels = None
depends_on = None
backward_compatible = False

# Mirrors framework.skills.validation: SKILL_NAME_PATTERN, MAX_SKILL_NAME_LENGTH, MAX_REQUIRED_SKILLS_PER_SKILL.
# Postgres does not order AND operands, so the array-type check is a CASE branch of its own: the array
# functions below never see a scalar or object.
_LEGACY = "frontmatter->'required_skills'"
_VALID_LEGACY_REQUIRED_SKILLS = f"""
    CASE
        WHEN jsonb_typeof({_LEGACY}) IS DISTINCT FROM 'array' THEN '[]'::jsonb
        WHEN jsonb_array_length({_LEGACY}) <= 20
            AND NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements({_LEGACY}) AS item(value)
                WHERE jsonb_typeof(item.value) <> 'string'
            )
        THEN CASE
            WHEN NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements_text({_LEGACY}) AS item(name)
                WHERE length(item.name) > 64 OR item.name !~ '^[a-z0-9]+(-[a-z0-9]+)*$' OR item.name = skills.name
            )
            AND (SELECT count(DISTINCT item.name) FROM jsonb_array_elements_text({_LEGACY}) AS item(name))
                = jsonb_array_length({_LEGACY})
            THEN {_LEGACY}
            ELSE '[]'::jsonb
        END
        ELSE '[]'::jsonb
    END
"""


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE skills ADD COLUMN required_skills JSONB NOT NULL DEFAULT '[]'::jsonb"))
    op.execute(
        sa.text(f"""
            UPDATE skills SET
                required_skills = {_VALID_LEGACY_REQUIRED_SKILLS},
                frontmatter = frontmatter - 'required_skills'
            WHERE frontmatter ? 'required_skills'
        """)
    )


def downgrade() -> None:
    op.execute(
        sa.text("""
            UPDATE skills SET frontmatter = frontmatter || jsonb_build_object('required_skills', required_skills)
            WHERE required_skills <> '[]'::jsonb
        """)
    )
    op.execute(sa.text("ALTER TABLE skills DROP COLUMN required_skills"))
