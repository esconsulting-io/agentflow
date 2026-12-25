"""Integration dependencies persisted on customer tool definitions.

Tenant-facing tool availability can depend on whether a tenant has configured
the integration a tool needs. Code-defined tools declare theirs on ``@tool``;
a customer tool carries the ones parsed from its own tenant's stored definition.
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


__all__ = [
    "IntegrationDependencyMode",
    "IntegrationToolDependency",
    "parse_tool_integration_dependencies",
]
