"""Permission helpers for tool management endpoints."""

from agentflow_core.app.endpoints.control_plane_permissions import (
    has_resource_scope_for_machine,
    require_resource_scope_for_machine,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal

_TOOL_ADMIN_SCOPES = {"tools:admin", "tools:*"}


def has_tool_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> bool:
    """Whether the principal may write tools under ``scope`` (machine principals need the scope)."""
    return has_resource_scope_for_machine(current_user, scope, admin_scopes=_TOOL_ADMIN_SCOPES)


def require_tool_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> None:
    """Require a concrete tool scope for machine principals.

    Human admin authorization is resolved by the tenant-admin guard from the
    token's ``agentflow:admin`` permission. Call sites should run that guard
    first and then use this helper to keep M2M tool writes narrowly scoped.
    """
    require_resource_scope_for_machine(current_user, scope, admin_scopes=_TOOL_ADMIN_SCOPES, scope_kind="tool")
