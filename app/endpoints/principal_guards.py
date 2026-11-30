"""Reusable token-authoritative principal guard helpers for endpoint modules."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.identity.authorization import (
    TENANT_ADMIN_SCOPE,
    is_dev_bypass_principal,
    principal_has_scope,
    principal_is_tenant_admin,
    scope_values_include_scope as scope_values_include_scope,
)

MACHINE_CONVERSATIONS_SCOPE = "agentflow:conversations"
MACHINE_CONVERSATIONS_ALL_SCOPE = "agentflow:conversations:all"
MACHINE_CONVERSATIONS_DEBUG_SCOPE = "agentflow:conversations:debug"
MACHINE_CANCELLATIONS_SCOPE = "agentflow:cancellations"
MACHINE_AGENT_CHAT_SCOPE = "agentflow:agent:chat"
MACHINE_PROMPT_BLOCK_SYSTEM_SCOPE = "agentflow:prompt-blocks:system"
MACHINE_EVAL_CHAT_SCOPE = "agentflow:evals:chat"
MACHINE_EVAL_AGENTS_SCOPE = "agentflow:evals:agents"
MACHINE_LLM_KEY_RESOLVE_SCOPE = "agentflow:llm-key:resolve"
MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE = "agentflow:goals:continuations:request"
MACHINE_RECOMMENDATIONS_GENERATE_SCOPE = "agentflow:recommendations:generate"
MACHINE_SCHEDULED_JOBS_SCOPE = "agentflow:scheduled-jobs"
MACHINE_TENANT_ADMIN_SCOPE = TENANT_ADMIN_SCOPE
BRANDING_WRITE_SCOPE = "agentflow:branding:write"
AGENT_IDENTITY_WRITE_SCOPE = "agentflow:agent-identity:write"


def _machine_has_scope(current_principal: AuthenticatedPrincipal, required_scope: str) -> bool:
    return principal_has_scope(current_principal, required_scope)


def require_machine_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a machine token principal."""
    if current_principal.principal_kind != "service":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def require_scoped_machine_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Require a machine token carrying the endpoint-specific scope."""
    if is_dev_bypass_principal(current_principal):
        return
    require_machine_principal(current_principal, detail=detail)
    if not _machine_has_scope(current_principal, required_scope):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Machine token is missing required scope: {required_scope}",
        )


def require_user_or_scoped_machine_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Allow normal users, or machine principals with an explicit delegated-user scope."""
    if current_principal.principal_kind == "human":
        return
    if current_principal.principal_kind == "service" and _machine_has_scope(current_principal, required_scope):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


def require_user_or_scoped_machine_principal_any(
    current_principal: AuthenticatedPrincipal,
    *,
    required_scopes: tuple[str, ...],
    detail: str,
) -> None:
    """Allow normal users, or machine principals with at least one accepted scope."""
    if not required_scopes:
        raise ValueError("required_scopes must be non-empty")
    if current_principal.principal_kind == "human":
        return
    if current_principal.principal_kind == "service" and any(
        _machine_has_scope(current_principal, scope) for scope in required_scopes
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


def require_user_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a user token principal."""
    if current_principal.principal_kind != "human":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


async def require_tenant_admin_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the caller may administer tenant-level settings.

    User and machine principals authorize exclusively from the signed
    ``agentflow:admin`` permission. Integrators map their native roles into
    AgentFlow permissions at token issuance; request-time authorization never
    calls an integrator control plane.

    Local-dev bypass: the ``dev|local-dev-user`` mock principal is treated
    as admin so integration tests don't need a signed Auth0 token for every
    admin-gated endpoint.
    """
    if principal_is_tenant_admin(current_principal):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def require_tenant_scope_or_admin_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Require a verified user or machine principal with a narrow scope or tenant-admin authority."""
    if current_principal.principal_kind not in {"human", "service"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if principal_has_scope(current_principal, required_scope):
        return
    await require_tenant_admin_principal(current_principal, detail=detail)


async def is_tenant_admin_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> bool:
    """Return true for user or machine principals with tenant-admin scope."""
    try:
        await require_tenant_admin_principal(current_principal, detail=detail)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            return False
        raise
    return True


async def is_tenant_admin_user_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> bool:
    """Return true only for user principals with tenant-admin scope.

    ``require_tenant_admin_principal`` deliberately accepts scoped machine
    principals for admin control-plane facades. Data-plane owner/public checks
    need narrower semantics: a machine token represents its delegated user, not
    every user in the tenant.
    """
    if current_principal.principal_kind != "human":
        return False
    return await is_tenant_admin_principal(current_principal, detail=detail)
