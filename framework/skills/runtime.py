"""Run-specific playbook composition without persistent skill grants."""

from framework.context.tool_context import get_artifacts, get_runtime_resources
from framework.services.runtime_resource_catalog import runtime_resource_catalog
from framework.skills.skill import Skill


async def list_runtime_skills(
    *,
    db,
    agent_id: str,
    scope: list[str] | None = None,
    goal_mode_active: bool = False,
    tool_names: frozenset[str] | None = None,
) -> list[Skill]:
    """Return the run's bound composition, or compose it from the agent's resource roots."""
    bound = get_runtime_resources()
    if bound is not None:
        return list(bound.skills)
    return (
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
