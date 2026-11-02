"""Run-specific artifact composition without persistent output grants."""

from framework.artifacts.catalog import Artifact
from framework.context.tool_context import get_runtime_resources, get_skills, get_tools, is_goal_mode_active
from framework.services.runtime_resource_catalog import runtime_resource_catalog


async def list_runtime_artifacts(
    *, db, agent_id: str, scope: list[str] | None = None, include_body: bool = False
) -> list[Artifact]:
    """Return the run's bound composition, or compose it from the agent's resource roots."""
    bound = get_runtime_resources()
    if bound is not None and not include_body:
        return list(bound.artifacts)
    tool_names = get_tools()
    return (
        await runtime_resource_catalog(
            db=db,
            agent_id=agent_id,
            artifact_scope=scope,
            skill_scope=get_skills(),
            tool_names=tool_names,
            omit_unavailable_producers=tool_names is None,
            goal_mode_active=is_goal_mode_active(),
            include_body=include_body,
        )
    ).artifacts
