"""Tool execution-auth contract."""

from __future__ import annotations

from typing import Any, Literal, TypeAlias, cast

from framework.context.tool_context import get_auth_principal, get_bearer_token, get_tenant_id, get_user_id
from framework.extensions.registry import extension_registry

ToolAuth: TypeAlias = Literal["user", "service", "internal"]
TOOL_AUTH_VALUES: frozenset[str] = frozenset(("user", "service", "internal"))
ADMIN_RESOURCE_TOOL_NAMES = frozenset({"read_resource", "create_resource", "update_resource", "delete_resource"})


def validate_tool_auth(auth: Any, *, tool_name: str) -> ToolAuth | None:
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
    tool_auth = validate_tool_auth(auth, tool_name=tool_name)
    if supports_async and tool_auth is None:
        raise ValueError(f"Tool {tool_name!r} must declare auth='service' or auth='internal' when supports_async=True")
    if supports_async and tool_auth == "user":
        raise ValueError(
            f"Tool {tool_name!r} cannot set auth='user' with supports_async=True; "
            "background jobs do not persist request bearer tokens"
        )
    return tool_auth


def require_connected_tool_account(tool_name: str, auth: ToolAuth | None) -> None:
    principal = get_auth_principal()
    if (
        auth in {"user", "internal"}
        and principal is not None
        and principal.principal_kind == "human"
        and not principal.has_personal_account
    ):
        raise ValueError(f"Tool '{tool_name}' requires a connected personal account. Connect your account to continue.")


def require_tool_runtime_policy(
    *,
    tool_name: str,
    auth: Any,
    supports_async: Any,
    blocking: bool,
) -> ToolAuth | None:
    if not isinstance(blocking, bool):
        raise TypeError(f"blocking for tool {tool_name!r} must be a boolean")

    tool_auth = validate_tool_execution_policy(
        tool_name=tool_name,
        auth=auth,
        supports_async=supports_async,
    )
    require_connected_tool_account(tool_name, tool_auth)
    if not blocking and not supports_async:
        raise ValueError(f"Tool '{tool_name}' does not support async execution; omit blocking=false.")
    if tool_auth == "user":
        bearer = get_bearer_token()
        if not isinstance(bearer, str) or not bearer.strip():
            raise ValueError(f"Tool '{tool_name}' requires user auth from the active request.")
        if not blocking:
            raise ValueError(f"Tool '{tool_name}' requires user auth and cannot run asynchronously.")
    elif tool_auth == "internal":
        tenant_id = get_tenant_id()
        user_id = get_user_id()
        if not tenant_id or not user_id:
            raise ValueError(f"Tool '{tool_name}' requires tenant and user context for internal auth.")
        if not extension_registry.internal_proxy_available():
            raise ValueError(f"Tool '{tool_name}' requires the installation’s internal proxy authentication.")
    return tool_auth


__all__ = [
    "TOOL_AUTH_VALUES",
    "ToolAuth",
    "validate_tool_auth",
    "require_tool_runtime_policy",
    "validate_tool_execution_policy",
]
