"""Preserve saved skills' canvas capabilities after retiring the canvas tools.

Revision 0378 preserves direct tool assignments. Skills also store tool requirements,
including tenant-authored and inactive skills. Replace those requirements with the
corresponding artifact requirements before bootstrap archives the retired tools.
Authored content, existing artifact requirements and selections remain unchanged.

An existing full list of 20 artifacts can grow to 22. The preceding release rejects
that list, so deployment must hold old services until the new runtime is promoted.
Repeating this conversion changes no rows or revisions.

Revision ID: 0382_migrate_retired_canvas_skill_requirements
Revises: 0378_grant_canvas_artifacts_from_retired_tools
Create Date: 2026-11-27
"""

from alembic import op
import sqlalchemy as sa

revision = "0382_migrate_retired_canvas_skill_requirements"
down_revision = "0378_grant_canvas_artifacts_from_retired_tools"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE skills
            SET required_tools = required_tools - 'create_html_canvas' - 'create_motion_html_canvas',
                required_artifacts = required_artifacts
                    || CASE WHEN required_tools ? 'create_html_canvas'
                                AND NOT (required_artifacts ? 'html_canvas')
                            THEN '["html_canvas"]'::jsonb ELSE '[]'::jsonb END
                    || CASE WHEN required_tools ? 'create_motion_html_canvas'
                                AND NOT (required_artifacts ? 'motion_html_canvas')
                            THEN '["motion_html_canvas"]'::jsonb ELSE '[]'::jsonb END,
                revision = revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE required_tools ?| ARRAY['create_html_canvas', 'create_motion_html_canvas']
            """
        )
    )


def downgrade() -> None:
    # Restoring retired dependencies loses the capability and can overwrite later authored changes.
    pass
