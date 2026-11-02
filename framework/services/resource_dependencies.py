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


def resource_dependencies() -> ResourceGraph:
    """Code-declared edges; tenant-editable skill edges are added from ``skills`` rows by each reader.

    Each edge has exactly one declaration: a tool names the artifact types it
    produces (``@tool(required_artifacts=...)``) and its playbooks
    (``TOOL_REQUIRED_SKILLS``); an artifact names the tools and skills it needs
    (``@artifact(required_tools=..., required_skills=...)``); a skill's own
    ``required_tools`` / ``required_artifacts`` live on its catalog row.
    """
    # Discovery is complete before tenant convergence or request processing.
    # Keep these imports out of low-level catalog initialization.
    from framework.artifacts.defaults import get_artifact_defaults
    from framework.registry import tool_registry
    from framework.skills.catalog import SKILL_COMPANIONS
    from framework.tools.catalog import ARTIFACT_LOADER_TOOL_NAME, TOOL_COMPANIONS, TOOL_REQUIRED_SKILLS

    graph: ResourceGraph = {}

    def add(owner: ResourceRef, dependencies: set[ResourceRef]) -> None:
        graph.setdefault(owner, set()).update(dependencies)

    for tool, names in TOOL_COMPANIONS.items():
        add(("tool", tool), {("tool", name) for name in names})
    for tool, names in TOOL_REQUIRED_SKILLS.items():
        add(("tool", tool), {("skill", name) for name in names})
    for tool in tool_registry.list_all_tools():
        if tool.required_artifacts:
            add(("tool", tool.name), {("artifact", name) for name in tool.required_artifacts})
    for skill, names in SKILL_COMPANIONS.items():
        add(("skill", skill), {("skill", name) for name in names})
    for artifact in get_artifact_defaults():
        ref: ResourceRef = ("artifact", artifact.name)
        add(ref, {("tool", name) for name in artifact.required_tools})
        add(ref, {("skill", name) for name in artifact.required_skills})
        if artifact.llm_authored:
            add(ref, {("tool", ARTIFACT_LOADER_TOOL_NAME)})
    return graph


def dependency_rows() -> list[dict[str, str]]:
    return [
        {
            "owner_kind": owner[0],
            "owner": owner[1],
            "kind": dependency[0],
            "name": dependency[1],
            "reason": "Artifacts"
            if dependency == ("tool", "load_artifact_spec")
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
