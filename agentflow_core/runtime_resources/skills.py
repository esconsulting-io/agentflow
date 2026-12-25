"""Run-specific skill composition without persistent skill grants."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentflow_core.context.tool_context import get_artifacts, get_auth_principal, get_runtime_resources
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.skills.skill import Skill

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


async def list_runtime_skills(
    *,
    db: PostgreSQLSessionPool,
    agent_id: str,
    scope: list[str] | None = None,
    goal_mode_active: bool = False,
    tool_names: frozenset[str] | None = None,
) -> list[Skill]:
    """Return the skills this run may see: its bound composition, or one composed from the agent's resource roots.

    This is the one answer to "which skills may this run see": it also applies
    the caller's signed runtime policy (``runtime_resource_is_enabled``), so
    callers never filter the result by principal again.
    """
    bound = get_runtime_resources()
    if bound is not None:
        skills = list(bound.skills)
    else:
        skills = (
            await runtime_resource_catalog(
                db=db,
                agent_id=agent_id,
                skill_scope=scope,
                artifact_scope=get_artifacts(),
                tool_names=tool_names,
                omit_unavailable_producers=tool_names is None,
                goal_mode_active=goal_mode_active,
            )
        ).skills
    principal = get_auth_principal()
    return [
        skill
        for skill in skills
        if runtime_resource_is_enabled(principal, resource_type="skill", resource_name=skill.name, resource_id=skill.id)
    ]
