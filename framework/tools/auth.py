"""Tool execution-auth contract."""

from __future__ import annotations

from typing import Any, Literal, TypeAlias, cast

ToolAuth: TypeAlias = Literal["user", "service", "internal"]
TOOL_AUTH_VALUES: frozenset[str] = frozenset(("user", "service", "internal"))


def normalize_tool_auth(auth: Any, *, tool_name: str) -> ToolAuth | None:
    if auth is None:
        return None
    if not isinstance(auth, str):
        raise TypeError(f"auth for tool {tool_name!r} must be a string or None")
    if auth not in TOOL_AUTH_VALUES:
        allowed = ", ".join(sorted(TOOL_AUTH_VALUES))
        raise ValueError(f"Invalid auth for tool {tool_name!r}: expected one of {allowed}, got {auth!r}")
    return cast(ToolAuth, auth)


def validate_tool_execution_policy(
    *,
    tool_name: str,
    auth: Any,
    supports_async: Any,
) -> ToolAuth | None:
    if not isinstance(supports_async, bool):
        raise TypeError(f"supports_async for tool {tool_name!r} must be a boolean")
    normalized_auth = normalize_tool_auth(auth, tool_name=tool_name)
    if supports_async and normalized_auth is None:
        raise ValueError(f"Tool {tool_name!r} must declare auth='service' or auth='internal' when supports_async=True")
    if supports_async and normalized_auth == "user":
        raise ValueError(
            f"Tool {tool_name!r} cannot set auth='user' with supports_async=True; "
            "background jobs do not persist request bearer tokens"
        )
    return normalized_auth


__all__ = ["TOOL_AUTH_VALUES", "ToolAuth", "normalize_tool_auth", "validate_tool_execution_policy"]
