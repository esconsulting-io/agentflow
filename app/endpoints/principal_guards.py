"""Reusable principal guard helpers for endpoint modules."""

from fastapi import HTTPException, status

from framework.middleware.auth0_middleware import Auth0User


def require_machine_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a machine token principal."""
    if current_principal.principal_type != "machine":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_user_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a user token principal."""
    if current_principal.principal_type != "user":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )
