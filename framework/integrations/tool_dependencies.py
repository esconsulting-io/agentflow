"""Tool-to-integration dependency declarations.

The tool registry remains code/static, but tenant-facing tool availability can
depend on whether a tenant has configured the integration a tool needs. These
bindings are intentionally small and explicit so integration rollout changes do
not get hidden in tool implementation code.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class IntegrationDependencyMode(StrEnum):
    """How a tool depends on an integration."""

    REQUIRED = "required"
    OPTIONAL = "optional"
    RUNTIME_ONLY = "runtime_only"


@dataclass(frozen=True)
class IntegrationToolDependency:
    integration_id: str
    tool_name: str
    mode: IntegrationDependencyMode


_TOOL_DEPENDENCIES: tuple[IntegrationToolDependency, ...] = (
    IntegrationToolDependency(
        integration_id="perplexity",
        tool_name="search_web",
        mode=IntegrationDependencyMode.REQUIRED,
    ),
)

_CUSTOMER_TOOL_DEPENDENCIES: dict[str, tuple[IntegrationToolDependency, ...]] = {}


def parse_tool_integration_dependencies(tool_name: str, entries: object) -> tuple[IntegrationToolDependency, ...]:
    """Parse persisted ``[{"integration_id": ..., "mode": ...}]`` entries; malformed entries raise ``ValueError``."""
    if not isinstance(entries, list):
        raise ValueError(f"Tool {tool_name!r} integration_dependencies must be a list, got {type(entries).__name__}")
    parsed: list[IntegrationToolDependency] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Tool {tool_name!r} integration_dependencies entries must be objects, got {entry!r}")
        integration_id = entry.get("integration_id")
        mode_raw = entry.get("mode")
        if not isinstance(integration_id, str) or not integration_id or integration_id != integration_id.strip():
            raise ValueError(f"Tool {tool_name!r} integration dependency has an invalid integration_id: {entry!r}")
        try:
            mode = IntegrationDependencyMode(mode_raw)
        except ValueError:
            allowed = ", ".join(mode.value for mode in IntegrationDependencyMode)
            raise ValueError(
                f"Tool {tool_name!r} integration dependency {integration_id!r} has invalid mode {mode_raw!r}; "
                f"expected one of: {allowed}"
            ) from None
        parsed.append(IntegrationToolDependency(integration_id=integration_id, tool_name=tool_name, mode=mode))
    return tuple(parsed)


def register_customer_tool_integration_dependencies(tool_name: str, deps: list[dict[str, str]]) -> None:
    """Register DB-backed integration dependencies for one customer tool."""
    parsed = parse_tool_integration_dependencies(tool_name, deps)
    if parsed:
        _CUSTOMER_TOOL_DEPENDENCIES[tool_name] = parsed
    else:
        _CUSTOMER_TOOL_DEPENDENCIES.pop(tool_name, None)


def clear_customer_tool_integration_dependencies() -> None:
    _CUSTOMER_TOOL_DEPENDENCIES.clear()


def get_tool_integration_dependencies(tool_name: str) -> tuple[IntegrationToolDependency, ...]:
    """Return integration dependencies declared for one LLM-callable tool."""
    static = tuple(dependency for dependency in _TOOL_DEPENDENCIES if dependency.tool_name == tool_name)
    dynamic = _CUSTOMER_TOOL_DEPENDENCIES.get(tool_name, ())
    return static + dynamic


def get_required_integration_ids_for_tool(tool_name: str) -> tuple[str, ...]:
    """Return required integration ids for ``tool_name``."""
    return tuple(
        dependency.integration_id
        for dependency in get_tool_integration_dependencies(tool_name)
        if dependency.mode == IntegrationDependencyMode.REQUIRED
    )


def get_tool_names_for_integration(
    integration_id: str,
    *,
    mode: IntegrationDependencyMode | None = None,
) -> tuple[str, ...]:
    """Return tool names bound to ``integration_id``, optionally filtered by mode."""
    return tuple(
        dependency.tool_name
        for dependency in _TOOL_DEPENDENCIES
        if dependency.integration_id == integration_id and (mode is None or dependency.mode == mode)
    )


def integration_dependency_payload(tool_name: str) -> list[dict[str, str]]:
    """Stable API payload shape for one tool's integration dependencies."""
    return [
        {"integration_id": dependency.integration_id, "mode": dependency.mode.value}
        for dependency in get_tool_integration_dependencies(tool_name)
    ]


__all__ = [
    "IntegrationDependencyMode",
    "IntegrationToolDependency",
    "clear_customer_tool_integration_dependencies",
    "get_required_integration_ids_for_tool",
    "get_tool_integration_dependencies",
    "get_tool_names_for_integration",
    "integration_dependency_payload",
    "parse_tool_integration_dependencies",
    "register_customer_tool_integration_dependencies",
]
