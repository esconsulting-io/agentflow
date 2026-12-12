"""Compose live skill and artifact catalogs from independent agent resource roots."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from framework.artifacts.catalog import Artifact, list_artifacts
from framework.artifacts.defaults import is_llm_authored_artifact_type
from framework.context.tool_context import get_auth_principal
from framework.database.proposed_assignments import UnsavedSkill, active_proposed_setup, assignment_text
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.goals import GOAL_SKILL_NAME
from framework.identity.principal import AuthenticatedPrincipal
from framework.services.resource_dependencies import (
    ResourceGraph,
    ResourceRef,
    resource_closure,
    resource_dependencies,
)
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


async def _independent_tools(session: AsyncSession, agent_id: str, names: Collection[str]) -> set[str]:
    rows = await session.execute(
        assignment_text(
            "SELECT t.name FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
            "WHERE a.agent_id = :agent_id AND a.archived_at IS NULL AND (t.available = true AND t.archived_at IS NULL) "
            "AND t.name = ANY(CAST(:names AS text[])) AND (a.assignment_source <> 'system_default' "
            "OR a.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true')"
        ),
        {"agent_id": agent_id, "names": sorted(names)},
    )
    return set(rows.scalars())


def _resource_enabled(principal: AuthenticatedPrincipal | None, ref: ResourceRef, resource: Any) -> bool:
    return runtime_resource_is_enabled(
        principal,
        resource_type="artifact_type" if ref[0] == "artifact" else "skill",
        resource_name=ref[1],
        resource_id=resource.id,
    )


_Enabled = Callable[[ResourceRef, Any], bool]


def _unsaved_skill(skill_id: str, definition: UnsavedSkill) -> Skill:
    return Skill(
        id=skill_id,
        name=definition.name,
        description=definition.description,
        body=definition.body,
        tags=tuple(definition.tags),
        required_tools=frozenset(definition.required_tools),
        required_artifacts=frozenset(definition.required_artifacts),
        required_skills=frozenset(definition.required_skills),
        available=True,
        created_by_user_id=None,
        is_system_skill=False,
        created_at=None,
        updated_at=None,
        revision=1,
        frontmatter=definition.frontmatter,
        owner_scope=None,
    )


async def _assigned_skills(
    session: AsyncSession,
    *,
    db,
    agent_id: str,
    skill_scope: list[str] | None,
    selected: RuntimeResourceCatalog | None,
    goal_mode_active: bool,
    enabled: _Enabled,
) -> list[Skill]:
    """The agent's independently selected skills, with its setup's unsaved skills replacing namesakes."""
    assigned_skills = [
        s
        for s in (
            selected.skills
            if selected is not None
            else await list_skills(db=db, agent_id=agent_id, scope=skill_scope, session=session)
        )
        if (goal_mode_active or s.name != GOAL_SKILL_NAME) and enabled(("skill", s.name), s)
    ]
    setup = active_proposed_setup(agent_id)
    if setup is None:
        return assigned_skills
    unsaved = {skill.name: _unsaved_skill(skill_id, skill) for skill_id, skill in setup.skills.items()}
    if code_managed := sorted(s.name for s in assigned_skills if s.name in unsaved and s.is_system_skill):
        raise ResourceCompositionError(f"An unsaved skill cannot replace a code-managed skill: {code_managed}")
    if disabled := sorted(name for name, skill in unsaved.items() if not enabled(("skill", name), skill)):
        raise ResourceCompositionError(f"Unsaved skills are unavailable under the current runtime policy: {disabled}")
    return [*(skill for skill in assigned_skills if skill.name not in unsaved), *unsaved.values()]


async def _assigned_artifacts(
    session: AsyncSession,
    *,
    db,
    agent_id: str,
    artifact_scope: list[str] | None,
    include_body: bool,
    selected: RuntimeResourceCatalog | None,
    enabled: _Enabled,
) -> list[Artifact]:
    return [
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


async def _root_refs(
    session: AsyncSession,
    *,
    agent_id: str,
    assigned_skills: list[Skill],
    assigned_artifacts: list[Artifact],
    selected: RuntimeResourceCatalog | None,
    candidates: set[str],
    tool_names: frozenset[str] | None,
    goal_mode_active: bool,
    independent_tool_names: set[str],
) -> set[ResourceRef]:
    """Independent selections are the only roots; records independently assigned tools as it reads them."""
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
    return roots


def _add_resource_edges(graph: ResourceGraph, skills: dict[str, Skill], artifacts: dict[str, Artifact]) -> None:
    for skill in skills.values():
        dependencies: set[ResourceRef] = {("tool", name) for name in skill.required_tools}
        dependencies.update(("artifact", name) for name in skill.required_artifacts)
        dependencies.update(("skill", name) for name in skill.required_skills)
        dependencies.add(("tool", SKILL_LOADER_TOOL_NAME))
        graph.setdefault(("skill", skill.name), set()).update(dependencies)
    for artifact in artifacts.values():
        if is_llm_authored_artifact_type(artifact.name):
            graph.setdefault(("artifact", artifact.name), set()).add(("tool", ARTIFACT_LOADER_TOOL_NAME))


async def _load_dependency_closure(
    session: AsyncSession,
    *,
    db,
    graph: ResourceGraph,
    seeds: set[ResourceRef],
    skills: dict[str, Skill],
    artifacts: dict[str, Artifact],
    include_body: bool,
) -> None:
    """Read the skills and artifacts the seeds' closure reaches into ``skills``/``artifacts``, extending ``graph``."""
    _add_resource_edges(graph, skills, artifacts)
    required = resource_closure(seeds, graph)

    def potential() -> set[ResourceRef]:
        return required | {ref for owner, deps in graph.items() for ref in (owner, *deps)}

    # A loaded skill row can add edges to further skills, so read one batch per graph depth until closed.
    requested_skills: set[str] = set()
    while any(kind == "skill" and name not in skills.keys() | requested_skills for kind, name in required):
        missing_skills = {name for kind, name in potential() if kind == "skill"} - skills.keys() - requested_skills
        requested_skills.update(missing_skills)
        available = await list_skills(db=db, names=sorted(missing_skills), session=session)
        skills.update((skill.name, skill) for skill in available)
        _add_resource_edges(graph, skills, artifacts)
        required = resource_closure(seeds, graph)
    missing_artifacts = {name for kind, name in potential() if kind == "artifact"} - artifacts.keys()
    if any(kind == "artifact" and name not in artifacts for kind, name in required):
        available_artifacts = await list_artifacts(
            db=db, names=sorted(missing_artifacts), include_body=include_body, session=session
        )
        artifacts.update((artifact.name, artifact) for artifact in available_artifacts)


@dataclass
class _Composition:
    """The closed resource graph plus the run limits that decide which roots and producers survive."""

    graph: ResourceGraph
    skills: dict[str, Skill]
    artifacts: dict[str, Artifact]
    enabled: _Enabled
    skill_scope: list[str] | None
    artifact_scope: list[str] | None
    tool_names: frozenset[str] | None
    omit_unavailable_producers: bool
    callable_producers: set[ResourceRef]
    omitted_roots: set[ResourceRef] = field(default_factory=set)
    omitted_producers: set[ResourceRef] = field(default_factory=set)

    def unavailable(self, refs: set[ResourceRef]) -> str | None:
        for kind, name in sorted(refs):
            if kind == "tool":
                continue
            resource = self.skills.get(name) if kind == "skill" else self.artifacts.get(name)
            if resource is None or not self.enabled((kind, name), resource):
                return f"Required {kind} is missing or disabled: {name}"
            scope = self.skill_scope if kind == "skill" else self.artifact_scope
            if scope is not None and resource.id not in scope:
                raise ResourceCompositionError(f"Run {kind} scope excludes required {kind} dependencies")
        required_tools = {name for kind, name in refs if kind == "tool"}
        effective_tools = (
            self.tool_names - {name for _, name in self.omitted_producers} if self.tool_names is not None else None
        )
        if effective_tools is not None and (missing_tools := required_tools - effective_tools):
            return f"Run tool scope excludes required tool dependencies: {', '.join(sorted(missing_tools))}"
        return None

    def omit_unavailable_callable_producers(self) -> None:
        """Omit (or reject) callable producers until every remaining one composes."""
        while True:
            newly_omitted = set()
            for producer in sorted(self.callable_producers - self.omitted_producers):
                if error := self.unavailable(resource_closure({producer}, self.graph)):
                    if not self.omit_unavailable_producers:
                        raise ResourceCompositionError(error)
                    newly_omitted.add(producer)
            if not newly_omitted:
                return
            self.omitted_producers.update(newly_omitted)

    def surviving_roots(self, roots: set[ResourceRef]) -> set[ResourceRef]:
        surviving: set[ResourceRef] = set()
        for root in sorted(roots):
            if root in self.omitted_producers:
                self.omitted_roots.add(root)
                continue
            error = self.unavailable(resource_closure({root}, self.graph))
            scope = self.skill_scope if root[0] == "skill" else self.artifact_scope
            if not error:
                surviving.add(root)
                continue
            if (
                (root[0] == "tool" and not self.omit_unavailable_producers)
                or scope is not None
                or root == ("skill", GOAL_SKILL_NAME)
            ):
                raise ResourceCompositionError(error)
            self.omitted_roots.add(root)
            if root[0] == "tool":
                self.omitted_producers.add(root)
        return surviving

    def omit_producers_outside(self, required: set[ResourceRef]) -> None:
        for producer in sorted(self.callable_producers - self.omitted_producers):
            if any(
                kind != "tool" and (kind, name) not in required
                for kind, name in resource_closure({producer}, self.graph)
            ):
                if not self.omit_unavailable_producers:
                    raise ResourceCompositionError(
                        f"Callable tool has unavailable resource dependencies: {producer[1]}"
                    )
                self.omitted_producers.add(producer)


async def _unavailable_tool_names(
    composition: _Composition,
    *,
    db,
    agent_id: str,
    required_tools: frozenset[str],
    selected: RuntimeResourceCatalog | None,
    candidates: set[str],
    independent_tool_names: set[str],
) -> set[str]:
    """Tools only an omitted root or producer needed, minus anything the agent holds independently."""
    omitted_dependencies = resource_closure(
        composition.omitted_roots | composition.omitted_producers, composition.graph
    )
    unavailable_tools = {name for kind, name in omitted_dependencies if kind == "tool"}
    unavailable_tools.difference_update(required_tools, BASELINE_TOOL_LABELS)
    if composition.tool_names is not None:
        unavailable_tools.intersection_update(composition.tool_names)
    if selected is None and not candidates and unavailable_tools:
        async with session_scope(db, None) as session:
            independent_tool_names.update(await _independent_tools(session, agent_id, unavailable_tools))
    unavailable_tools.difference_update(independent_tool_names)
    unavailable_tools.update(name for _, name in composition.omitted_producers)
    return unavailable_tools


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
) -> RuntimeResourceCatalog:
    """Read roots and dependency metadata in one tenant session; never write grants.

    Bounded bulk reads close the graph in memory, including cycles. Independent
    selections are the only roots, so a managed tool cannot revive a removed or
    policy-disabled skill/artifact. Explicit per-run scopes remain limits.
    """
    graph = resource_dependencies()
    enabled = partial(_resource_enabled, get_auth_principal())
    candidates = {name for kind, name in graph if kind == "tool"}
    if tool_names is not None:
        candidates &= tool_names
    callable_producers: set[ResourceRef] = {("tool", name) for name in candidates} if tool_names is not None else set()
    independent_tool_names: set[str] = set()
    async with session_scope(db, None) as session:
        assigned_skills = await _assigned_skills(
            session,
            db=db,
            agent_id=agent_id,
            skill_scope=skill_scope,
            selected=selected,
            goal_mode_active=goal_mode_active,
            enabled=enabled,
        )
        assigned_artifacts = await _assigned_artifacts(
            session,
            db=db,
            agent_id=agent_id,
            artifact_scope=artifact_scope,
            include_body=include_body,
            selected=selected,
            enabled=enabled,
        )
        roots = await _root_refs(
            session,
            agent_id=agent_id,
            assigned_skills=assigned_skills,
            assigned_artifacts=assigned_artifacts,
            selected=selected,
            candidates=candidates,
            tool_names=tool_names,
            goal_mode_active=goal_mode_active,
            independent_tool_names=independent_tool_names,
        )
        skills = {s.name: s for s in assigned_skills}
        artifacts = {a.name: a for a in assigned_artifacts}
        await _load_dependency_closure(
            session,
            db=db,
            graph=graph,
            seeds=roots | callable_producers,
            skills=skills,
            artifacts=artifacts,
            include_body=include_body,
        )

    composition = _Composition(
        graph=graph,
        skills=skills,
        artifacts=artifacts,
        enabled=enabled,
        skill_scope=skill_scope,
        artifact_scope=artifact_scope,
        tool_names=tool_names,
        omit_unavailable_producers=omit_unavailable_producers,
        callable_producers=callable_producers,
    )
    composition.omit_unavailable_callable_producers()
    required = resource_closure(composition.surviving_roots(roots), graph)
    composition.omit_producers_outside(required)
    required_tools = frozenset(name for kind, name in required if kind == "tool")

    unavailable_tools: set[str] = set()
    if omit_unavailable_producers:
        unavailable_tools = await _unavailable_tool_names(
            composition,
            db=db,
            agent_id=agent_id,
            required_tools=required_tools,
            selected=selected,
            candidates=candidates,
            independent_tool_names=independent_tool_names,
        )
    resolved_skills = [skills[name] for kind, name in sorted(required) if kind == "skill"]
    setup = active_proposed_setup(agent_id)
    if setup is not None and not setup.skills.keys() <= {skill.id for skill in resolved_skills}:
        raise ResourceCompositionError("The selected agent lacks resources required by the unsaved skill")
    return RuntimeResourceCatalog(
        skills=resolved_skills,
        artifacts=[artifacts[name] for kind, name in sorted(required) if kind == "artifact"],
        tool_names=required_tools,
        unavailable_tool_names=frozenset(unavailable_tools),
    )
