"""Reusable principal guard helpers for endpoint modules.

Tenant-admin identity is the Syncly Core API's responsibility — the product
``users`` table (Sequelize ``User`` model) carries ``permissionType`` and
that field is the source of truth. AgentFlow's user-principal admin guards
forward the verified Auth0 JWT to Core API's ``{ me { permissionType } }``
GraphQL query and gate on the result. Machine principals (M2M client-
credentials tokens — there's no User row for service accounts) keep the
explicit ``agentflow:admin`` scope check.

See ``framework/services/syncly_user_service.py`` for the lookup + cache.
"""

from fastapi import HTTPException, status

from app.middleware.auth0_middleware import Auth0User
from config.settings import settings
from framework.services.syncly_user_service import get_user_permission_type

MACHINE_CONVERSATIONS_SCOPE = "agentflow:conversations"
MACHINE_CONVERSATIONS_ALL_SCOPE = "agentflow:conversations:all"
MACHINE_CONVERSATIONS_DEBUG_SCOPE = "agentflow:conversations:debug"
MACHINE_CANCELLATIONS_SCOPE = "agentflow:cancellations"
MACHINE_AGENT_CHAT_SCOPE = "agentflow:agent:chat"
MACHINE_JOURNEY_CHAT_SCOPE = "agentflow:journey:chat"
MACHINE_JOURNEY_SCHEDULED_TASK_SCOPE = "agentflow:journey:scheduled-task"
MACHINE_PROMPT_BLOCK_SYSTEM_SCOPE = "agentflow:prompt-blocks:system"
MACHINE_EVAL_CHAT_SCOPE = "agentflow:evals:chat"
MACHINE_EVAL_AGENTS_SCOPE = "agentflow:evals:agents"
MACHINE_LLM_KEY_RESOLVE_SCOPE = "agentflow:llm-key:resolve"
MACHINE_TENANT_ADMIN_SCOPE = "agentflow:admin"

# Local-dev convenience: the bypass user from ``_get_dev_user`` has no Auth0
# token, so we can't call the Core API on its behalf. Treat it as admin so
# admin-gated routes work in dev / integration tests without spinning up
# the full Auth0 + Core API stack. **Only honored when DEV_AUTH_BYPASS is
# explicitly enabled** — otherwise an Auth0-issued token whose ``sub`` is
# coincidentally ``dev|local-dev-user`` (e.g. via a custom database
# connection) would bypass the Core API lookup and inherit tenant-admin in
# production.
_DEV_BYPASS_USER_ID = "dev|local-dev-user"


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


async def require_tenant_admin_principal(current_principal: Auth0User, *, detail: str) -> None:
    """Fail closed unless the caller may administer tenant-level settings.

    User principals: looked up against the Syncly product ``users`` table
    via the Core API (``permissionType == "admin"``). Machine principals
    (M2M): keep the explicit ``agentflow:admin`` scope check, since service
    accounts don't have a User row.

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

    if current_principal.auth0_user_id == _DEV_BYPASS_USER_ID and settings.DEV_AUTH_BYPASS:
        return

    raw_token = current_principal.raw_token
    if not raw_token:
        # User principal with no JWT to forward — should not happen on real
        # Auth0 traffic. Fail closed rather than silently degrade.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    permission_type = await get_user_permission_type(
        auth0_user_id=current_principal.auth0_user_id,
        tenant_name=current_principal.tenant_name,
        raw_token=raw_token,
    )
    if permission_type != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def is_tenant_admin_principal(current_principal: Auth0User, *, detail: str) -> bool:
    """Return true for user or machine principals with tenant-admin scope."""
    try:
        await require_tenant_admin_principal(current_principal, detail=detail)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            return False
        raise
    return True


async def is_tenant_admin_user_principal(current_principal: Auth0User, *, detail: str) -> bool:
    """Return true only for user principals with tenant-admin scope.

    ``require_tenant_admin_principal`` deliberately accepts scoped machine
    principals for admin control-plane facades. Data-plane owner/public checks
    need narrower semantics: a machine token represents its delegated user, not
    every user in the tenant.
    """
    if getattr(current_principal, "principal_type", None) != "user":
        return False
    return await is_tenant_admin_principal(current_principal, detail=detail)
