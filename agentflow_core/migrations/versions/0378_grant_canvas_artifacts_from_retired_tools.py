"""Grant the canvas artifact types to agents that reached them only through the retired canvas tools.

``create_html_canvas`` and ``create_motion_html_canvas`` declared ``required_artifacts`` (``html_canvas`` /
``motion_html_canvas``), so an agent holding the tool composed the artifact type and its playbook at run time without
a saved grant. The tools no longer exist; canvases are authored inline from the artifact type alone. For every agent
with an active assignment of either tool, this inserts an ``agent_artifacts`` grant of the matching system artifact
type with the assignment's ``assignment_source``. The ``motion_html_canvas`` type's playbook requires
``html_canvas`` through ``html-template-registry``, as the retired motion tool did. An existing grant, active or
not, is an explicit decision and is kept. The ``agent_tools`` rows are left to the boot sync, which archives the
retired tools.

``backward_compatible = True``: the grants are valid assignments under the previous release.

Revision ID: 0378_grant_canvas_artifacts_from_retired_tools
Revises: 0377_fail_goal_turn_review_jobs
Create Date: 2026-11-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0378_grant_canvas_artifacts_from_retired_tools"
down_revision = "0377_fail_goal_turn_review_jobs"
branch_labels = None
depends_on = None
backward_compatible = True

_ARTIFACT_BY_RETIRED_TOOL = {
    "create_html_canvas": "html_canvas",
    "create_motion_html_canvas": "motion_html_canvas",
}


def upgrade() -> None:
    for tool_name, artifact_name in _ARTIFACT_BY_RETIRED_TOOL.items():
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
            ).bindparams(tool_name=tool_name, artifact_name=artifact_name)
        )


def downgrade() -> None:
    # The grants are valid under either code, and a grant may since have become the agent's own choice.
    pass
