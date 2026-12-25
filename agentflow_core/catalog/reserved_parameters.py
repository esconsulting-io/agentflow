"""Validate reserved tool arguments before constructing a tool."""

from typing import Any

RESERVED_TOOL_EXECUTION_PARAM_NAMES: frozenset[str] = frozenset({"blocking"})


def _reserved_param_error(tool_name: str, param_name: str) -> ValueError:
    return ValueError(f"Tool {tool_name!r} parameter {param_name!r} is reserved for framework use")


def reject_reserved_tool_parameters(tool_name: str, schema: dict[str, Any]) -> None:
    """Refuse an author-declared JSON argument schema that declares a parameter the framework reserves."""
    declared: set[str] = set()
    properties = schema.get("properties")
    if isinstance(properties, dict):
        declared.update(properties)
    required = schema.get("required")
    if isinstance(required, list):
        declared.update(name for name in required if isinstance(name, str))
    reserved = sorted(declared & RESERVED_TOOL_EXECUTION_PARAM_NAMES)
    if reserved:
        raise _reserved_param_error(tool_name, reserved[0])
