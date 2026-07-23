"""Reusable principal guard helpers for endpoint modules.

Tenant-admin identity has two trusted sources:

- AgentFlow Auth user-exchange tokens carry signed scopes. A user-exchange
  token with ``agentflow:admin`` is authoritative for standalone AgentFlow
  tenants such as Honeycomb apps.
- Legacy user tokens still resolve admin status through Syncly Core API's
  ``{ me { permissionType } }`` GraphQL query.

Machine principals (M2M client-credentials tokens) also use the explicit
``agentflow:admin`` scope check because service accounts do not have a
product user row.
"""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
    is_delegated_user_exchange_principal,
)
import config.settings as config_settings
from config.settings import settings
from framework.plugins.defaults import SYNCLY_ADMIN_PROVIDER_ID
from framework.services.syncly_user_service import get_user_permission_type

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
MACHINE_TENANT_ADMIN_SCOPE = "agentflow:admin"
BRANDING_WRITE_SCOPE = "agentflow:branding:write"
AGENT_IDENTITY_WRITE_SCOPE = "agentflow:agent-identity:write"

# Local-dev convenience: the bypass user from ``_get_dev_user`` has no Auth0
# token, so we can't call the Core API on its behalf. Treat it as admin so
# admin-gated routes work in dev / integration tests without spinning up
# the full Auth0 + Core API stack. **Only honored when DEV_AUTH_BYPASS is
# explicitly enabled** — otherwise an Auth0-issued token whose ``sub`` is
# coincidentally ``dev|local-dev-user`` (e.g. via a custom database
# connection) would bypass the Core API lookup and inherit tenant-admin in
# production.
_DEV_BYPASS_USER_ID = "dev|local-dev-user"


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
    return current_principal.identity.subject == _DEV_BYPASS_USER_ID and settings.DEV_AUTH_BYPASS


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


def _tenant_name_for_admin_lookup(current_principal: AuthenticatedPrincipal) -> str:
    return (
        getattr(current_principal, "admin_tenant_name", None) or getattr(current_principal, "tenant_name", None) or ""
    )


async def require_tenant_admin_principal(current_principal: AuthenticatedPrincipal, *, detail: str) -> None:
    """Fail closed unless the caller may administer tenant-level settings.

    AgentFlow Auth user-exchange tokens authorize directly from the signed
    ``agentflow:admin`` scope. Legacy user principals are looked up against
    the Syncly product ``users`` table via the Core API
    (``permissionType == "admin"``). Machine principals (M2M) use the same
    explicit ``agentflow:admin`` scope check because service accounts do not
    have a User row.

    Local-dev bypass: the ``dev|local-dev-user`` mock principal is treated
    as admin so integration tests don't need a Core API mock for every
    admin-gated endpoint.
    """
    principal_type = getattr(current_principal, "principal_type", None)

    if principal_type == "machine":
        if _machine_has_scope(current_principal, MACHINE_TENANT_ADMIN_SCOPE):
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if principal_type != "user":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if _user_has_tenant_admin_scope(current_principal):
        return

    if is_delegated_user_exchange_principal(current_principal):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if is_dev_bypass_principal(current_principal):
        return

    if config_settings.AGENTFLOW_ADMIN_AUTH_PROVIDER != SYNCLY_ADMIN_PROVIDER_ID:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    if current_principal.identity.provider != "auth0":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    permission_type = await get_user_permission_type(
        auth0_user_id=current_principal.identity.subject,
        tenant_name=_tenant_name_for_admin_lookup(current_principal),
    )
    if permission_type != "admin":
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
