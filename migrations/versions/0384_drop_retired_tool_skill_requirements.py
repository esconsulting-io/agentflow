"""Remove saved skills' requirements on retired tools so tenant bootstrap can converge them.

Tenant convergence raises ``RequiredToolError`` for any selected skill whose ``required_tools`` names a tool
missing from the catalog, which fails the whole tenant's bootstrap. Revisions 0278 and 0372 moved direct
assignments of ``read_file`` and ``model_election``; no earlier revision rewrote skill requirements for these
retired tools. This revision rewrites ``skills.required_tools`` for tenant-authored, system and inactive rows:

* a retired tool with a successor is replaced by it (``model_election`` -> ``model_council``,
  ``read_file`` -> ``read_attachment``, ``create_artifact_for_review`` -> ``create_artifact``), keeping a single
  entry when the skill already requires the successor;
* a retired tool without a successor (``get_user_location``, ``get_current_weather``, ``get_weather_forecast``,
  ``validate_artifact``) is removed.

Authored content, other requirements and selections remain unchanged. A changed row's ``revision`` advances so
open editors holding the earlier revision must reload. The rewrite never grows a list, so the per-skill
requirement limit holds. Repeating the upgrade changes no rows or revisions.

``backward_compatible = True``: the schema is unchanged and every successor is a tool in the previous release,
which therefore reads and converges the rewritten rows.

The downgrade is a no-op. Restoring a retired requirement fails bootstrap again and can overwrite later
authored changes.

Revision ID: 0384_drop_retired_tool_skill_requirements
Revises: 0381_drop_reflection
Create Date: 2026-11-27
"""

from alembic import op
import sqlalchemy as sa

revision = "0384_drop_retired_tool_skill_requirements"
down_revision = "0381_drop_reflection"
branch_labels = None
depends_on = None
backward_compatible = True

_SUCCESSORS = {
    "model_election": "model_council",
    "read_file": "read_attachment",
    "create_artifact_for_review": "create_artifact",
}
_REMOVED = ("get_user_location", "get_current_weather", "get_weather_forecast", "validate_artifact")


def upgrade() -> None:
    for retired, successor in _SUCCESSORS.items():
        op.execute(
            sa.text(
                """
                UPDATE skills
                SET required_tools = (required_tools - CAST(:retired AS text))
                        || CASE WHEN required_tools ? :successor THEN '[]'::jsonb
                                ELSE jsonb_build_array(CAST(:successor AS text)) END,
                    revision = revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE required_tools ? :retired
                """
            ).bindparams(retired=retired, successor=successor)
        )
    op.execute(
        sa.text(
            """
            UPDATE skills
            SET required_tools = required_tools - CAST(:removed AS text[]),
                revision = revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE required_tools ?| CAST(:removed AS text[])
            """
        ).bindparams(removed=list(_REMOVED))
    )


def downgrade() -> None:
    # Restoring retired requirements fails bootstrap again and can overwrite later authored changes.
    pass
