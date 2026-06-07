"""Permission helpers for tool management endpoints."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import Auth0User

_TOOL_ADMIN_SCOPES = {"tools:admin", "tools:*"}


def require_tool_scope_for_machine(current_user: Auth0User, scope: str) -> None:
    """Require a concrete tool scope for machine principals.

    Human admin authorization is resolved by the tenant-admin guard from either
    auth-service ``agentflow:admin`` claims or Syncly Core's ``permissionType``.
    Browser user tokens are not expected to carry Auth0 ``tools:*`` scopes, so
    call sites should run the tenant-admin guard first and then use this helper
    to keep M2M tool writes scoped.
    """
    if current_user.principal_type != "machine":
        return

    scopes = set(current_user.token_scopes)
    if scope in scopes or scopes.intersection(_TOOL_ADMIN_SCOPES):
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Missing required tool scope: {scope}",
    )
