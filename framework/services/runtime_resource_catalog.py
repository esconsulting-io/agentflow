"""Compose live skill and artifact catalogs from independent agent resource roots."""

from dataclasses import dataclass

from sqlalchemy import text

from framework.artifacts.catalog import _SELECT, Artifact, _row_to_artifact, list_artifacts
from framework.artifacts.defaults import is_llm_authored_artifact_type
from framework.context.tool_context import get_auth_principal
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.services.agent_tool_assignment_service import session_scope
from framework.services.resource_dependencies import ResourceGraph, ResourceRef, resource_dependencies
from framework.skills.catalog import GOAL_SKILL_NAME
from framework.skills.skill import Skill, _row_to_skill, list_skills


@dataclass(frozen=True)
class RuntimeResourceCatalog:
    skills: list[Skill]
    artifacts: list[Artifact]
    tool_names: frozenset[str] = frozenset()


def _closure(roots: set[ResourceRef], graph: ResourceGraph) -> set[ResourceRef]:
    resolved = set(roots)
    pending = list(roots)
    while pending:
        for dependency in graph.get(pending.pop(), ()):
            if dependency not in resolved:
                resolved.add(dependency)
                pending.append(dependency)
    return resolved


async def runtime_resource_catalog(
    *,
    db,
    agent_id: str,
    skill_scope: list[str] | None = None,
    artifact_scope: list[str] | None = None,
    tool_names: frozenset[str] | None = None,
    goal_mode_active: bool = False,
    include_body: bool = False,
    selected: RuntimeResourceCatalog | None = None,
) -> RuntimeResourceCatalog:
    """Read roots and dependency metadata in one tenant session; never write grants.

    Bounded bulk reads close the graph in memory, including cycles. Independent
    selections are the only roots, so a managed tool cannot revive a removed or
    policy-disabled skill/artifact. Explicit per-run scopes remain limits.
    """
    graph = resource_dependencies()
    principal = get_auth_principal()

    def enabled(ref: ResourceRef, resource) -> bool:
        return runtime_resource_is_enabled(
            principal,
            resource_type="artifact_type" if ref[0] == "artifact" else "skill",
            resource_name=ref[1],
            resource_id=resource.id,
        )

    candidates = {name for kind, name in graph if kind == "tool"}
    if tool_names is not None:
        candidates &= tool_names
    async with session_scope(db, None) as session:
        assigned_skills = [
            s
            for s in (
                selected.skills
                if selected is not None
                else await list_skills(db=db, agent_id=agent_id, scope=skill_scope, session=session)
            )
            if (goal_mode_active or s.name != GOAL_SKILL_NAME) and enabled(("skill", s.name), s)
        ]
        assigned_artifacts = [
            a
            for a in (
                selected.artifacts
                if selected is not None
                else await list_artifacts(
                    db=db, agent_id=agent_id, scope=artifact_scope, include_body=include_body, session=session
                )
            )
            if enabled(("artifact", a.name), a)
        ]
        roots: set[ResourceRef] = {("skill", s.name) for s in assigned_skills}
        roots.update(("artifact", a.name) for a in assigned_artifacts)
        if selected is not None:
            roots.update(("tool", name) for name in selected.tool_names)
        elif candidates:
            rows = await session.execute(
                text(
                    "SELECT t.name FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
                    "WHERE a.agent_id = :agent_id AND a.is_active = true AND t.is_active = true "
                    "AND t.name = ANY(CAST(:names AS text[])) AND (a.assignment_source <> 'system_default' "
                    "OR a.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true')"
                ),
                {"agent_id": agent_id, "names": sorted(candidates)},
            )
            roots.update(("tool", name) for name in rows.scalars())
        if goal_mode_active:
            roots.add(("skill", GOAL_SKILL_NAME))
        skills = {s.name: s for s in assigned_skills}
        artifacts = {a.name: a for a in assigned_artifacts}

        def add_resource_edges() -> None:
            for skill in skills.values():
                graph.setdefault(("skill", skill.name), set()).update(
                    {("tool", name) for name in skill.required_tools} | {("tool", "load_skill")}
                )
            for artifact in artifacts.values():
                if is_llm_authored_artifact_type(artifact.name):
                    graph.setdefault(("artifact", artifact.name), set()).add(("tool", "load_artifact_spec"))

        add_resource_edges()
        required = _closure(roots, graph)
        potential = required | {ref for owner, deps in graph.items() for ref in (owner, *deps)}
        missing_skills = {name for kind, name in potential if kind == "skill"} - skills.keys()
        missing_artifacts = {name for kind, name in potential if kind == "artifact"} - artifacts.keys()
        if any(kind == "skill" and name not in skills for kind, name in required):
            rows = await session.execute(
                text(
                    "SELECT id, name, description, '' AS body, tags, required_tools, "
                    "enabled AS is_available_in_catalog, NULL AS is_registered_to_agent, "
                    "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                    "FROM skills WHERE name = ANY(CAST(:names AS text[])) AND is_active = true AND enabled = true"
                ),
                {"names": sorted(missing_skills)},
            )
            skills.update((s.name, s) for s in map(_row_to_skill, rows.all()))
            add_resource_edges()
            required = _closure(roots, graph)
        if any(kind == "artifact" and name not in artifacts for kind, name in required):
            projection = _SELECT if include_body else _SELECT.replace("icon, body,", "icon, '' AS body,")
            rows = await session.execute(
                text(
                    projection + " WHERE name = ANY(CAST(:names AS text[])) AND is_active = true AND available = true"
                ),
                {"names": sorted(missing_artifacts)},
            )
            artifacts.update((a.name, a) for a in map(_row_to_artifact, rows.all()))

    for kind, name in required:
        if kind == "tool":
            continue
        resource = skills.get(name) if kind == "skill" else artifacts.get(name)
        if resource is None or not enabled((kind, name), resource):
            raise ValueError(f"Required {kind} is missing or disabled: {name}")
        scope = skill_scope if kind == "skill" else artifact_scope
        if scope is not None and resource.id not in scope:
            raise ValueError(f"Run {kind} scope excludes required {kind} dependencies")
    return RuntimeResourceCatalog(
        skills=[skills[name] for kind, name in sorted(required) if kind == "skill"],
        artifacts=[artifacts[name] for kind, name in sorted(required) if kind == "artifact"],
        tool_names=frozenset(name for kind, name in required if kind == "tool"),
    )
