"""Reusable principal guard helpers for endpoint modules."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import Auth0User
from config.settings import AGENTFLOW_ADMIN_SCOPES

MACHINE_CONVERSATIONS_SCOPE = "agentflow:conversations"
MACHINE_CANCELLATIONS_SCOPE = "agentflow:cancellations"

_TENANT_ADMIN_SCOPES = frozenset(
    {
        "admin",
        "tenant:admin",
        "llm:admin",
        "llm:config:write",
        "agentflow:admin",
    }
)


def _machine_has_scope(current_principal: Auth0User, required_scope: str) -> bool:
    scopes = set(current_principal.token_scopes or [])
    namespace = required_scope.split(":", 1)[0]
    return required_scope in scopes or f"{namespace}:*" in scopes


def require_machine_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a machine token principal."""
    if current_principal.principal_type != "machine":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_user_or_scoped_machine_principal(
    current_principal: Auth0User,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Allow normal users, or machine principals with an explicit delegated-user scope."""
    if current_principal.principal_type == "user":
        return
    if current_principal.principal_type == "machine" and _machine_has_scope(current_principal, required_scope):
        return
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


def require_admin_principal(current_principal: Auth0User, *, detail: str = "AgentFlow admin scope required.") -> None:
    """Fail closed unless the user token carries one of the configured admin scopes."""
    require_user_principal(current_principal, detail=detail)
    token_scopes = set(current_principal.token_scopes or [])
    if not token_scopes.intersection(AGENTFLOW_ADMIN_SCOPES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_tenant_admin_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the caller may administer tenant-level settings.

    AgentFlow does not own the product user table, so tenant-admin identity is
    conveyed through token scopes/permissions from the upstream auth service for
    direct user calls. Trusted machine principals are accepted for the Syncly API
    facade after it performs the product-admin check.
    """
    if current_principal.principal_type == "machine":
        return
    require_user_principal(current_principal, detail="This endpoint requires a user principal.")
    if not (_TENANT_ADMIN_SCOPES & set(current_principal.token_scopes or [])):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )
