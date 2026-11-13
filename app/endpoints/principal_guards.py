"""Reusable token-authoritative principal guard helpers for endpoint modules."""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import AuthenticatedPrincipal
from config.settings import settings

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
MACHINE_TENANT_ADMIN_SCOPE = "agentflow:admin"
MODEL_CATALOG_MANAGE_SCOPE = "agentflow:model-catalog:manage"
BRANDING_WRITE_SCOPE = "agentflow:branding:write"
AGENT_IDENTITY_WRITE_SCOPE = "agentflow:agent-identity:write"

# Local-dev convenience: the bypass user from ``_get_dev_user`` has no Auth0
# token. Treat it as admin so
# admin-gated routes work in dev / integration tests without spinning up
# the full Auth0 stack. **Only honored when DEV_AUTH_BYPASS is
# explicitly enabled** — otherwise an Auth0-issued token whose ``sub`` is
# coincidentally ``dev|local-dev-user`` (e.g. via a custom database
# connection) would inherit tenant-admin in production.
_DEV_BYPASS_USER_ID = "dev|local-dev-user"
_DEV_BYPASS_PROVIDER = "agentflow-dev"
_DEV_BYPASS_ISSUER = "agentflow://local-development"


def scope_values_include_scope(scopes: tuple[str, ...] | list[str], required_scope: str) -> bool:
    """Return true when scope values include an exact or hierarchical wildcard.

    ``agentflow:*`` remains supported for existing machine tokens, while
    narrower grants such as ``agentflow:conversations:*`` can authorize one
    API family without implicitly unlocking every AgentFlow capability.
    """
    scope_set = set(scopes)
    if required_scope in scope_set:
        return True
    if f"{required_scope}:*" in scope_set:
        return True

    parts = required_scope.split(":")
    for index in reversed(range(1, len(parts))):
        wildcard_scope = ":".join(parts[:index] + ["*"])
        if wildcard_scope in scope_set:
            return True
    return False


def principal_has_scope(current_principal: AuthenticatedPrincipal, required_scope: str) -> bool:
    """Return true when a principal has an exact or hierarchical wildcard scope."""
    return scope_values_include_scope(current_principal.token_scopes or (), required_scope)


def _machine_has_scope(current_principal: AuthenticatedPrincipal, required_scope: str) -> bool:
    return principal_has_scope(current_principal, required_scope)


def is_dev_bypass_principal(current_principal: AuthenticatedPrincipal) -> bool:
    if not settings.DEV_AUTH_BYPASS:
        return False
    identity = current_principal.identity
    if identity.subject == _DEV_BYPASS_USER_ID:
        return True
    # ``x-agentflow-user-id`` (or ``snc-userid``) can replace the subject while the local-dev issuer stays put.
    return identity.provider == _DEV_BYPASS_PROVIDER and identity.issuer == _DEV_BYPASS_ISSUER


def require_machine_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a machine token principal."""
    if current_principal.principal_type != "machine":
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
    if current_principal.principal_type == "user":
        return
    if current_principal.principal_type == "machine" and _machine_has_scope(current_principal, required_scope):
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
    if current_principal.principal_type == "user":
        return
    if current_principal.principal_type == "machine" and any(
        _machine_has_scope(current_principal, scope) for scope in required_scopes
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


def require_user_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the authenticated principal is a user token principal."""
    if current_principal.principal_type != "user":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def _user_has_tenant_admin_scope(current_principal: AuthenticatedPrincipal) -> bool:
    return current_principal.principal_type == "user" and principal_has_scope(
        current_principal, MACHINE_TENANT_ADMIN_SCOPE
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
    principal_type = getattr(current_principal, "principal_type", None)

    if principal_type == "machine":
        if _machine_has_scope(current_principal, MACHINE_TENANT_ADMIN_SCOPE):
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if principal_type != "user":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if _user_has_tenant_admin_scope(current_principal) or is_dev_bypass_principal(current_principal):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def require_model_catalog_manager_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    detail: str,
) -> None:
    """Require installation-level authority to mutate the shared model catalog."""
    if is_dev_bypass_principal(current_principal):
        return
    if getattr(current_principal, "principal_type", None) not in {"user", "machine"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if principal_has_scope(current_principal, MODEL_CATALOG_MANAGE_SCOPE):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def require_tenant_scope_or_admin_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    required_scope: str,
    detail: str,
) -> None:
    """Require a verified user or machine principal with a narrow scope or tenant-admin authority."""
    if getattr(current_principal, "principal_type", None) not in {"user", "machine"}:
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
    if getattr(current_principal, "principal_type", None) != "user":
        return False
    return await is_tenant_admin_principal(current_principal, detail=detail)
