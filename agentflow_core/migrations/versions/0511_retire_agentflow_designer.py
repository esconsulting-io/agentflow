"""Retire the ``AgentflowDesigner`` system agent rows left behind by its revert.

#3096 added ``AgentflowDesigner`` (``35e3fbd6-e145-46f2-b091-8db7e53b4ea2``) and #3108 reverted it the same day. Tenant
bootstrap had already seeded its row, and bootstrap never retires a system agent that code no longer registers: during
a rolling deploy an older task bootstraps tenants after a newer one, so it cannot tell a removed agent from one a newer
release added. With no implementation every ``/agents`` listing skips the row and logs it.

The row is archived, not deleted: its conversations, prompt configuration and grants stay, and a release that ships the
agent again restores it (bootstrap's upsert clears ``archived_at``). Only the live system row with that id and name
changes; a tenant agent that took the name is left alone. Repeating the upgrade changes nothing.

``backward_compatible = True``: no schema change, and the previous release does not register the agent either.

The downgrade restores the row as it was before the upgrade: live, and skipped by every listing again.

Revision ID: 0511_retire_agentflow_designer
Revises: 0510_drop_lifecycle_flags
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0511_retire_agentflow_designer"
down_revision = "0510_drop_lifecycle_flags"
branch_labels = None
depends_on = None
backward_compatible = True

_DESIGNER_ID = "35e3fbd6-e145-46f2-b091-8db7e53b4ea2"
_DESIGNER_NAME = "AgentflowDesigner"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            UPDATE agents
            SET archived_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE id = :agent_id AND name = :agent_name AND is_system_agent AND archived_at IS NULL
            """
        ),
        {"agent_id": _DESIGNER_ID, "agent_name": _DESIGNER_NAME},
    )


def downgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            UPDATE agents
            SET archived_at = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = :agent_id AND name = :agent_name AND is_system_agent AND archived_at IS NOT NULL
            """
        ),
        {"agent_id": _DESIGNER_ID, "agent_name": _DESIGNER_NAME},
    )
