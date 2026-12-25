"""Run-specific artifact composition without persistent output grants."""

from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.context.tool_context import (
    get_auth_principal,
    get_runtime_resources,
    get_skills,
    get_tools,
    is_goal_mode_active,
)
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.runtime_resources.composition import runtime_resource_catalog


async def list_runtime_artifacts(
    *, db, agent_id: str, scope: list[str] | None = None, include_body: bool = False
) -> list[Artifact]:
    """Return the run's bound composition, or compose it from the agent's resource roots."""
    bound = get_runtime_resources()
    if bound is not None and not include_body:
        if scope is None:
            return list(bound.artifacts)
        allowed = set(scope)
        return [spec for spec in bound.artifacts if spec.id in allowed]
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


async def tool_artifact_spec(db, runtime: ToolRuntimeContext, name: str) -> Artifact | None:
    """Use the same run catalog for edits, view controls, exports and reviews as for inline XML."""
    agent_id = runtime.identity.agent_id
    if not agent_id:
        return None
    scope = list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None
    catalog = await list_runtime_artifacts(db=db, agent_id=agent_id, scope=scope)
    for spec in catalog:
        if spec.name == name and runtime_resource_is_enabled(
            get_auth_principal(), resource_type="artifact_type", resource_name=name, resource_id=spec.id
        ):
            return spec
    return None
