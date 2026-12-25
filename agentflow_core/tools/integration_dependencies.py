"""Convert workspace requirements and tool declarations to catalog metadata."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from agentflow_core.exceptions import MalformedSchemaError
from agentflow_core.integrations.dependency_metadata import (
    ToolIntegrationDependency,
    ToolIntegrationDependencyInput,
    catalog_visible_integration_dependencies,
    normalize_tool_integration_dependencies,
)

if TYPE_CHECKING:
    from agentflow_core.connections.requirements import Connection


def workspace_connection_dependencies(requirements: Iterable[Connection]) -> tuple[ToolIntegrationDependency, ...]:
    """The integration dependencies a tool's ``owner="workspace"`` requirements express, one per capability.

    They feed the same catalog, availability and Integrations-page projections as declared dependencies.
    """
    return tuple(
        ToolIntegrationDependency(provider_id=requirement.provider, capability=capability)
        for requirement in requirements
        if requirement.owner == "workspace"
        for capability in requirement.capabilities
    )


def integration_dependencies_to_dicts(
    dependencies: Iterable[ToolIntegrationDependency],
    *,
    include_runtime_only: bool = False,
) -> list[dict[str, Any]]:
    visible_dependencies = (
        tuple(dependencies) if include_runtime_only else catalog_visible_integration_dependencies(dependencies)
    )
    return [dependency.to_dict() for dependency in visible_dependencies]


def resolve_tool_dependencies(
    name: str, declared: Sequence[ToolIntegrationDependencyInput] | None, requirements: Iterable[Connection]
) -> tuple[ToolIntegrationDependency, ...]:
    """A tool declares either workspace connection requirements or explicit dependencies."""
    normalized = normalize_tool_integration_dependencies(declared, owner_label=f"Tool {name!r}")
    workspace = workspace_connection_dependencies(requirements)
    if normalized and workspace:
        raise MalformedSchemaError(
            f"Tool '{name}' declares workspace connections in requires=, which express its integration "
            "dependencies; it must not also declare integration_dependencies"
        )
    return normalized or workspace
