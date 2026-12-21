"""Delete ``skill_files`` rows stored at the root path ``SKILL.md``.

A skill's ``SKILL.md`` is its body on the ``skills`` row, never a support file: discovery skips it, and every support
file path is validated to name no ``SKILL.md`` segment. Skill create and update requests accepted any support-file
path between revisions 0025 and the path validator, so a custom skill may hold a root ``SKILL.md`` row that no
reader shows. Deleting those rows lets support-file listings and searches read every row of a skill.

``backward_compatible = True``: the previous release excludes a root ``SKILL.md`` row from every support-file
listing and search, so it never shows these rows, and reading one by path is the only access it loses.

Revision ID: 0344_delete_root_skill_md_support_files
Revises: 0343_background_response_actions
Create Date: 2026-11-13
"""

from alembic import op

revision = "0344_delete_root_skill_md_support_files"
down_revision = "0343_background_response_actions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("DELETE FROM skill_files WHERE path = 'SKILL.md'")


def downgrade() -> None:
    # The deleted rows duplicated or contradicted the skill body and were excluded from every listing.
    pass
