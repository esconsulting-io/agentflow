"""Reusable principal guard helpers for endpoint modules."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import Auth0User
from config.settings import AGENTFLOW_ADMIN_SCOPES

MACHINE_CONVERSATIONS_SCOPE = "agentflow:conversations"
MACHINE_CONVERSATIONS_ALL_SCOPE = "agentflow:conversations:all"
MACHINE_CONVERSATIONS_DEBUG_SCOPE = "agentflow:conversations:debug"
MACHINE_CANCELLATIONS_SCOPE = "agentflow:cancellations"
MACHINE_EVAL_CHAT_SCOPE = "agentflow:evals:chat"
MACHINE_EVAL_AGENTS_SCOPE = "agentflow:evals:agents"
MACHINE_LLM_KEY_RESOLVE_SCOPE = "agentflow:llm-key:resolve"
MACHINE_TENANT_ADMIN_SCOPE = "agentflow:admin"

_TENANT_ADMIN_SCOPES = frozenset(
    {
        "admin",
        "tenant:admin",
        "llm:admin",
        "llm:config:write",
        "agentflow:admin",
    }
)


def principal_has_scope(current_principal: Auth0User, required_scope: str) -> bool:
    """Return true when a principal has an exact or hierarchical wildcard scope.

    ``agentflow:*`` remains supported for existing machine tokens, while
    narrower grants such as ``agentflow:conversations:*`` can authorize one
    API family without implicitly unlocking every AgentFlow capability.
    """
    scopes = set(current_principal.token_scopes or [])
    if required_scope in scopes:
        return True
    if f"{required_scope}:*" in scopes:
        return True

    parts = required_scope.split(":")
    for index in range(len(parts) - 1, 0, -1):
        wildcard_scope = ":".join(parts[:index] + ["*"])
        if wildcard_scope in scopes:
            return True
    return False


def _machine_has_scope(current_principal: Auth0User, required_scope: str) -> bool:
    return principal_has_scope(current_principal, required_scope)


def require_machine_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a machine token principal."""
    if current_principal.principal_type != "machine":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_scoped_machine_principal(
    current_principal: Auth0User,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Require a machine token carrying the endpoint-specific scope."""
    require_machine_principal(current_principal, detail=detail)
    if not _machine_has_scope(current_principal, required_scope):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Machine token is missing required scope: {required_scope}",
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
    token_scopes = set(getattr(current_principal, "token_scopes", None) or [])
    if not token_scopes.intersection(AGENTFLOW_ADMIN_SCOPES):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_tenant_admin_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the caller may administer tenant-level settings.

    AgentFlow does not own the product user table, so tenant-admin identity is
    conveyed through token scopes/permissions from the upstream auth service for
    direct user calls. The Syncly API facade may call with a machine principal,
    but it still needs an explicit AgentFlow admin scope on that token.
    """
    principal_type = getattr(current_principal, "principal_type", None)
    if principal_type == "machine" and _machine_has_scope(current_principal, MACHINE_TENANT_ADMIN_SCOPE):
        return
    if principal_type != "user":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )
    if not (_TENANT_ADMIN_SCOPES & set(getattr(current_principal, "token_scopes", None) or [])):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def is_tenant_admin_principal(current_principal: Auth0User, *, detail: str) -> bool:
    """Return true for user or machine principals with tenant-admin scope."""
    try:
        require_tenant_admin_principal(current_principal, detail=detail)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            return False
        raise
    return True


def is_tenant_admin_user_principal(current_principal: Auth0User, *, detail: str) -> bool:
    """Return true only for user principals with tenant-admin scope.

    ``require_tenant_admin_principal`` deliberately accepts scoped machine
    principals for admin control-plane facades. Data-plane owner/public checks
    need narrower semantics: a machine token represents its delegated user, not
    every user in the tenant.
    """
    if getattr(current_principal, "principal_type", None) != "user":
        return False
    return is_tenant_admin_principal(current_principal, detail=detail)
