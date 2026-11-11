"""Restore MainAgent's former authoring assignments once after removing isolation.

The old bootstrap disabled these rows without recording whether a user had
previously disabled them. Restore the six known grants once; subsequent explicit
user choices remain authoritative. Installation exclusions are applied by normal
bootstrap after migrations. No resource definitions or conversation data change.
"""

import uuid

from alembic import op
from sqlalchemy import text

revision = "0268_restore_main_authoring"
down_revision = "0267_catalog_owner_activation"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    for table, column, namespace, names in (
        (
            "agent_skills",
            "skill_id",
            "a3f5e1b2-0000-0000-0000-000000000001",
            ["artifact-authoring", "skill-authoring", "tool-authoring"],
        ),
        (
            "agent_artifacts",
            "artifact_id",
            "a3f5e1b2-0000-0000-0000-000000000002",
            ["draft_artifact_renderer", "draft_skill", "draft_tool"],
        ),
    ):
        op.get_bind().execute(
            text(
                f"UPDATE {table} AS assignment SET is_active = true "
                "FROM agents AS agent "
                "WHERE assignment.agent_id = agent.id AND agent.name = 'MainAgent' "
                "AND agent.is_system_agent = true AND assignment.is_active = false "
                f"AND assignment.{column} = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": [str(uuid.uuid5(uuid.UUID(namespace), name)) for name in names]},
        )


def downgrade() -> None:
    # Re-disabling grants would overwrite choices made since the upgrade.
    pass
