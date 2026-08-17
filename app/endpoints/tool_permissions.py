"""Permission helpers for tool management endpoints."""

from fastapi import HTTPException

from app.endpoints.control_plane_permissions import require_resource_scope_for_machine
from app.middleware.auth0_middleware import AuthenticatedPrincipal

_TOOL_ADMIN_SCOPES = {"tools:admin", "tools:*"}


def require_tool_scope_for_machine(current_user: AuthenticatedPrincipal, scope: str) -> None:
    """Require a concrete tool scope for machine principals.

    Human admin authorization is resolved by the tenant-admin guard from the
    token's ``agentflow:admin`` permission. Call sites should run that guard
    first and then use this helper to keep M2M tool writes narrowly scoped.
    """
    try:
        require_resource_scope_for_machine(current_user, scope, admin_scopes=_TOOL_ADMIN_SCOPES)
    except HTTPException as exc:
        if exc.detail != f"Missing required resource scope: {scope}":
            raise
        exc.detail = f"Missing required tool scope: {scope}"
        raise
