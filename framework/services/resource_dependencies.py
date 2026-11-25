"""Code-owned dependency edges shared by catalog metadata and runtime composition."""

from typing import Literal

ResourceKind = Literal["tool", "skill", "artifact"]
ResourceRef = tuple[ResourceKind, str]
ResourceGraph = dict[ResourceRef, set[ResourceRef]]


def resource_closure(roots: set[ResourceRef], graph: ResourceGraph) -> set[ResourceRef]:
    resolved = set(roots)
    pending = list(roots)
    while pending:
        for dependency in graph.get(pending.pop(), ()):
            if dependency not in resolved:
                resolved.add(dependency)
                pending.append(dependency)
    return resolved


def tool_companions() -> dict[str, tuple[str, ...]]:
    """Each tool's direct tool dependencies, in declaration order.

    ``TOOL_COMPANIONS`` holds the explicit ones; a registered tool that declares
    ``@tool(required_skills=...)`` also depends on ``load_skill``, which reads them.
    """
    # Discovery is complete before tenant convergence or request processing.
    # Keep these imports out of low-level catalog initialization.
    from framework.registry import tool_registry
    from framework.tools.catalog import SKILL_LOADER_TOOL_NAME, TOOL_COMPANIONS

    companions = dict(TOOL_COMPANIONS)
    for tool in tool_registry.list_all_tools():
        if tool.required_skills:
            companions[tool.name] = (*companions.get(tool.name, ()), SKILL_LOADER_TOOL_NAME)
    return companions


def resource_dependencies() -> ResourceGraph:
    """Code-declared edges; tenant-editable skill edges are added from ``skills`` rows by each reader.

    Each edge has exactly one declaration: a tool names the artifact types it
    produces and the skills that teach it (``@tool(required_artifacts=...,
    required_skills=...)``); an artifact names the tools and skills it needs
    (``@artifact(required_tools=..., required_skills=...)``); a skill's own
    ``required_tools`` / ``required_artifacts`` / ``required_skills`` live on
    its catalog row. An artifact that accepts attachments needs ``create_artifact``.
    """
    from framework.artifacts.defaults import get_artifact_defaults
    from framework.registry import tool_registry
    from framework.tools.catalog import (
        ARTIFACT_CREATOR_TOOL_NAME,
        ARTIFACT_EDITOR_TOOL_NAMES,
        ARTIFACT_LOADER_TOOL_NAME,
    )

    graph: ResourceGraph = {}

    def add(owner: ResourceRef, dependencies: set[ResourceRef]) -> None:
        graph.setdefault(owner, set()).update(dependencies)

    for tool, names in tool_companions().items():
        add(("tool", tool), {("tool", name) for name in names})
    for tool in tool_registry.list_all_tools():
        if tool.required_artifacts:
            add(("tool", tool.name), {("artifact", name) for name in tool.required_artifacts})
        if tool.required_skills:
            add(("tool", tool.name), {("skill", name) for name in tool.required_skills})
    for artifact in get_artifact_defaults():
        ref: ResourceRef = ("artifact", artifact.name)
        add(ref, {("tool", name) for name in artifact.required_tools})
        add(ref, {("skill", name) for name in artifact.required_skills})
        if artifact.llm_authored:
            add(ref, {("tool", name) for name in (ARTIFACT_LOADER_TOOL_NAME, *ARTIFACT_EDITOR_TOOL_NAMES)})
        # Outbound drafts attach other artifacts by id, which only create_artifact returns within the turn.
        if artifact.accepts_attachments:
            add(ref, {("tool", ARTIFACT_CREATOR_TOOL_NAME)})
    return graph


def dependency_rows() -> list[dict[str, str]]:
    from framework.tools.catalog import ARTIFACT_EDITOR_TOOL_NAMES, ARTIFACT_LOADER_TOOL_NAME

    authoring_tools = {("tool", name) for name in (ARTIFACT_LOADER_TOOL_NAME, *ARTIFACT_EDITOR_TOOL_NAMES)}
    return [
        {
            "owner_kind": owner[0],
            "owner": owner[1],
            "kind": dependency[0],
            "name": dependency[1],
            "reason": "Artifacts"
            if dependency in authoring_tools
            else "Skills"
            if dependency == ("tool", "load_skill")
            else f"{owner[0].title()}: {owner[1]}",
        }
        for owner, dependencies in resource_dependencies().items()
        for dependency in sorted(dependencies)
    ]


def required_resource_names(
    kind: ResourceKind, name: str, required_kind: ResourceKind, *, graph: ResourceGraph | None = None
) -> list[str]:
    if graph is None:
        graph = resource_dependencies()
    root = (kind, name)
    found = resource_closure({root}, graph)
    return sorted(resource_name for resource_kind, resource_name in found - {root} if resource_kind == required_kind)
