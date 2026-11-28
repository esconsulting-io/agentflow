"""Grant podcast_episode to agents that reached it only through the retired podcast tool.

``create_podcast_episode`` declared ``required_artifacts=("podcast_episode",)`` and
``required_skills=("podcast-production",)``, so an agent holding the tool composed the artifact type and its
playbook at run time without a saved grant. The tool no longer exists; episodes are authored inline from the
artifact type alone. For every agent with an active assignment of the tool, this inserts an ``agent_artifacts``
grant of the system ``podcast_episode`` type with the assignment's ``assignment_source``. The playbook follows
through the type's ``required_skills``. An existing grant, active or not, is an explicit decision and is kept.
The ``agent_tools`` rows are left to the boot sync, which archives the retired tool.

Saved skills that require the tool would fail tenant bootstrap with ``RequiredToolError``, so the requirement is
removed from ``skills.required_tools`` for tenant-authored, system and inactive rows, advancing each changed row's
``revision``. Authored content, other requirements and selections remain unchanged. Repeating the upgrade changes
no rows.

``backward_compatible = True``: the grants are valid assignments, and a skill without the requirement is a valid
skill, under the previous release.

Revision ID: 0386_grant_podcast_artifact_from_retired_tool
Revises: 0384_drop_retired_tool_skill_requirements
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0386_grant_podcast_artifact_from_retired_tool"
down_revision = "0384_drop_retired_tool_skill_requirements"
branch_labels = None
depends_on = None
backward_compatible = True

_RETIRED_TOOL = "create_podcast_episode"
_ARTIFACT = "podcast_episode"


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source)
            SELECT assignment.agent_id, artifact.id, true, assignment.assignment_source
            FROM agent_tools AS assignment
            JOIN tools AS tool ON tool.id = assignment.tool_id AND tool.name = :tool_name AND tool.source = 'system'
            JOIN artifacts AS artifact ON artifact.name = :artifact_name AND artifact.created_by_user_id IS NULL
            WHERE assignment.is_active
            ON CONFLICT (agent_id, artifact_id) DO NOTHING
            """
        ).bindparams(tool_name=_RETIRED_TOOL, artifact_name=_ARTIFACT)
    )
    op.execute(
        sa.text(
            """
            UPDATE skills
            SET required_tools = required_tools - CAST(:tool_name AS text),
                revision = revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE required_tools ? :tool_name
            """
        ).bindparams(tool_name=_RETIRED_TOOL)
    )


def downgrade() -> None:
    # The grants are valid under either code and may since have become the agent's own choice; restoring the
    # skill requirement fails bootstrap again and can overwrite later authored changes.
    pass
