"""Compose live skill and artifact catalogs from independent agent resource roots."""

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.identity import MAIN_AGENT_NAME
from framework.artifacts.catalog import Artifact, list_artifacts
from framework.artifacts.defaults import is_llm_authored_artifact_type
from framework.context.tool_context import get_auth_principal
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.goals import GOAL_SKILL_NAME
from framework.models.skill_preview import SkillPreviewDefinition
from framework.prompts.settings_authoring import AUTHORING_RESOURCES, settings_authoring_resources
from framework.services.resource_dependencies import ResourceRef, resource_closure, resource_dependencies
from framework.skills.skill import Skill, list_skills
from framework.tools.catalog import ARTIFACT_LOADER_TOOL_NAME, BASELINE_TOOL_LABELS, SKILL_LOADER_TOOL_NAME
from framework.utils.db_session import session_scope


class ResourceCompositionError(ValueError):
    """A run's resource selection cannot compose; the caller must change it, so retrying cannot help."""


@dataclass(frozen=True)
class RuntimeResourceCatalog:
    skills: list[Skill]
    artifacts: list[Artifact]
    tool_names: frozenset[str] = frozenset()
    unavailable_tool_names: frozenset[str] = frozenset()
    skill_preview: SkillPreviewDefinition | None = None


async def _independent_tools(session: AsyncSession, agent_id: str, names: Collection[str]) -> set[str]:
    rows = await session.execute(
        text(
            "SELECT t.name FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
            "WHERE a.agent_id = :agent_id AND a.is_active = true AND (t.available = true AND t.archived_at IS NULL) "
            "AND t.name = ANY(CAST(:names AS text[])) AND (a.assignment_source <> 'system_default' "
            "OR a.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true')"
        ),
        {"agent_id": agent_id, "names": sorted(names)},
    )
    return set(rows.scalars())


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
    omit_unavailable_producers: bool = False,
    skill_preview: SkillPreviewDefinition | None = None,
    agent_name: str | None = None,
    origin_surface: str | None = None,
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
    callable_producers: set[ResourceRef] = {("tool", name) for name in candidates} if tool_names is not None else set()
    independent_tool_names: set[str] = set()
    async with session_scope(db, None) as session:
        excluded_roots: set[tuple[str, str]] = set()
        if agent_name == MAIN_AGENT_NAME and selected is None and (skill_scope is None or artifact_scope is None):
            managed = await session.execute(
                text("""SELECT 'skill',s.name FROM agent_skills a JOIN skills s ON s.id=a.skill_id
                    WHERE a.agent_id=:agent_id AND a.assignment_source='system_default' AND a.is_active
                    AND s.name=ANY(CAST(:skill_names AS text[]))
                    UNION ALL
                    SELECT 'artifact',r.name FROM agent_artifacts a JOIN artifacts r ON r.id=a.artifact_id
                    WHERE a.agent_id=:agent_id AND a.assignment_source='system_default' AND a.is_active
                    AND r.name=ANY(CAST(:artifact_names AS text[]))"""),
                {
                    "agent_id": agent_id,
                    "skill_names": sorted(name for kind, name in AUTHORING_RESOURCES if kind == "skill"),
                    "artifact_names": sorted(name for kind, name in AUTHORING_RESOURCES if kind == "artifact"),
                },
            )
            excluded_roots = {(row[0], row[1]) for row in managed} - settings_authoring_resources(origin_surface)
        assigned_skills = [
            s
            for s in (
                selected.skills
                if selected is not None
                else await list_skills(db=db, agent_id=agent_id, scope=skill_scope, session=session)
            )
            if (goal_mode_active or s.name != GOAL_SKILL_NAME)
            and enabled(("skill", s.name), s)
            and (skill_scope is not None or ("skill", s.name) not in excluded_roots)
        ]
        if skill_preview is not None:
            if skill_preview.agent_id != agent_id:
                raise ResourceCompositionError("Skill preview belongs to a different agent")
            draft_skill = skill_preview.as_skill()
            if any(skill.name == draft_skill.name and skill.is_system_skill for skill in assigned_skills):
                raise ResourceCompositionError("A draft preview cannot replace a code-managed skill")
            if not enabled(("skill", draft_skill.name), draft_skill):
                raise ResourceCompositionError("The draft skill is unavailable under the current runtime policy")
            assigned_skills = [skill for skill in assigned_skills if skill.name != draft_skill.name]
            assigned_skills.append(draft_skill)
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
            and (artifact_scope is not None or ("artifact", a.name) not in excluded_roots)
        ]
        roots: set[ResourceRef] = {("skill", s.name) for s in assigned_skills}
        roots.update(("artifact", a.name) for a in assigned_artifacts)
        if selected is not None:
            roots.update(("tool", name) for name in selected.tool_names)
            independent_tool_names.update(selected.tool_names)
        elif candidates:
            independent_tool_names.update(
                await _independent_tools(session, agent_id, candidates if tool_names is None else tool_names)
            )
            roots.update(("tool", name) for name in independent_tool_names.intersection(candidates))
        if goal_mode_active:
            roots.add(("skill", GOAL_SKILL_NAME))
        skills = {s.name: s for s in assigned_skills}
        artifacts = {a.name: a for a in assigned_artifacts}

        def add_resource_edges() -> None:
            for skill in skills.values():
                dependencies: set[ResourceRef] = {("tool", name) for name in skill.required_tools}
                dependencies.update(("artifact", name) for name in skill.required_artifacts)
                dependencies.update(("skill", name) for name in skill.required_skills)
                dependencies.add(("tool", SKILL_LOADER_TOOL_NAME))
                graph.setdefault(("skill", skill.name), set()).update(dependencies)
            for artifact in artifacts.values():
                if is_llm_authored_artifact_type(artifact.name):
                    graph.setdefault(("artifact", artifact.name), set()).add(("tool", ARTIFACT_LOADER_TOOL_NAME))

        add_resource_edges()
        required = resource_closure(roots | callable_producers, graph)

        def potential() -> set[ResourceRef]:
            return required | {ref for owner, deps in graph.items() for ref in (owner, *deps)}

        # A loaded skill row can add edges to further skills, so read one batch per graph depth until closed.
        requested_skills: set[str] = set()
        while any(kind == "skill" and name not in skills.keys() | requested_skills for kind, name in required):
            missing_skills = {name for kind, name in potential() if kind == "skill"} - skills.keys() - requested_skills
            requested_skills.update(missing_skills)
            available = await list_skills(db=db, names=sorted(missing_skills), session=session)
            skills.update((skill.name, skill) for skill in available)
            add_resource_edges()
            required = resource_closure(roots | callable_producers, graph)
        missing_artifacts = {name for kind, name in potential() if kind == "artifact"} - artifacts.keys()
        if any(kind == "artifact" and name not in artifacts for kind, name in required):
            available = await list_artifacts(
                db=db, names=sorted(missing_artifacts), include_body=include_body, session=session
            )
            artifacts.update((artifact.name, artifact) for artifact in available)

    omitted_roots: set[ResourceRef] = set()
    omitted_producers: set[ResourceRef] = set()

    def unavailable(refs: set[ResourceRef]) -> str | None:
        for kind, name in sorted(refs):
            if kind == "tool":
                continue
            resource = skills.get(name) if kind == "skill" else artifacts.get(name)
            if resource is None or not enabled((kind, name), resource):
                return f"Required {kind} is missing or disabled: {name}"
            scope = skill_scope if kind == "skill" else artifact_scope
            if scope is not None and resource.id not in scope:
                raise ResourceCompositionError(f"Run {kind} scope excludes required {kind} dependencies")
        required_tools = {name for kind, name in refs if kind == "tool"}
        effective_tools = tool_names - {name for _, name in omitted_producers} if tool_names is not None else None
        if effective_tools is not None and (missing_tools := required_tools - effective_tools):
            return f"Run tool scope excludes required tool dependencies: {', '.join(sorted(missing_tools))}"
        return None

    while True:
        newly_omitted = set()
        for producer in sorted(callable_producers - omitted_producers):
            if error := unavailable(resource_closure({producer}, graph)):
                if not omit_unavailable_producers:
                    raise ResourceCompositionError(error)
                newly_omitted.add(producer)
        if not newly_omitted:
            break
        omitted_producers.update(newly_omitted)
    surviving_roots: set[ResourceRef] = set()
    for root in sorted(roots):
        if root in omitted_producers:
            omitted_roots.add(root)
            continue
        error = unavailable(resource_closure({root}, graph))
        scope = skill_scope if root[0] == "skill" else artifact_scope
        if error:
            if (
                (root[0] == "tool" and not omit_unavailable_producers)
                or scope is not None
                or root
                == (
                    "skill",
                    GOAL_SKILL_NAME,
                )
            ):
                raise ResourceCompositionError(error)
            omitted_roots.add(root)
            if root[0] == "tool":
                omitted_producers.add(root)
        else:
            surviving_roots.add(root)
    required = resource_closure(surviving_roots, graph)
    for producer in sorted(callable_producers - omitted_producers):
        if any(kind != "tool" and (kind, name) not in required for kind, name in resource_closure({producer}, graph)):
            if not omit_unavailable_producers:
                raise ResourceCompositionError(f"Callable tool has unavailable resource dependencies: {producer[1]}")
            omitted_producers.add(producer)
    required_tools = frozenset(name for kind, name in required if kind == "tool")

    unavailable_tools: set[str] = set()
    if omit_unavailable_producers:
        omitted_dependencies = resource_closure(omitted_roots | omitted_producers, graph)
        unavailable_tools = {name for kind, name in omitted_dependencies if kind == "tool"}
        unavailable_tools.difference_update(required_tools, BASELINE_TOOL_LABELS)
        if tool_names is not None:
            unavailable_tools.intersection_update(tool_names)
        if selected is None and not candidates and unavailable_tools:
            async with session_scope(db, None) as session:
                independent_tool_names.update(await _independent_tools(session, agent_id, unavailable_tools))
        unavailable_tools.difference_update(independent_tool_names)
        unavailable_tools.update(name for _, name in omitted_producers)
    resolved_skills = [skills[name] for kind, name in sorted(required) if kind == "skill"]
    if skill_preview is not None and all(skill.id != skill_preview.skill_id for skill in resolved_skills):
        raise ResourceCompositionError("The selected agent lacks resources required by the draft skill")
    return RuntimeResourceCatalog(
        skills=resolved_skills,
        artifacts=[artifacts[name] for kind, name in sorted(required) if kind == "artifact"],
        tool_names=required_tools,
        unavailable_tool_names=frozenset(unavailable_tools),
        skill_preview=skill_preview,
    )
