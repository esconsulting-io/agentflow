"""Permission helpers for tool management endpoints."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import Auth0User
from config.settings import NON_PRODUCTION_ENVIRONMENTS, settings

_ADMIN_SCOPES = {"admin", "tools:admin", "tools:*"}


def require_tool_scope(current_user: Auth0User, scope: str) -> None:
    """Require a concrete tool scope unless running local/test code without scoped tokens."""
    token_scopes = getattr(current_user, "token_scopes", None)
    if token_scopes is None:
        return

    scopes = {str(item).strip() for item in token_scopes if str(item).strip()}
    if scope in scopes or scopes.intersection(_ADMIN_SCOPES):
        return

    if not scopes and settings.ENVIRONMENT.lower() in NON_PRODUCTION_ENVIRONMENTS:
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Missing required tool scope: {scope}",
    )
