"""Signed tenant-administration authority shared by API admission and framework data access."""

from config.settings import settings
from framework.identity.principal import (
    DEFAULT_LOCAL_DEV_SUBJECT,
    LOCAL_DEV_ISSUER,
    LOCAL_DEV_PROVIDER,
    AuthenticatedPrincipal,
)

TENANT_ADMIN_SCOPE = "agentflow:admin"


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


def is_dev_bypass_principal(current_principal: AuthenticatedPrincipal) -> bool:
    if not settings.DEV_AUTH_BYPASS:
        return False
    identity = current_principal.identity
    # ``x-agentflow-user-id`` (or ``snc-userid``) can replace the subject while the local-dev issuer stays put.
    return identity.kind == "human" and identity.provider == LOCAL_DEV_PROVIDER and identity.issuer == LOCAL_DEV_ISSUER


def principal_is_tenant_admin(principal: AuthenticatedPrincipal | None) -> bool:
    """Use only signed scope or the existing explicit local-dev human bypass."""
    if principal is None or principal.principal_kind not in {"human", "service"}:
        return False
    return principal_has_scope(principal, TENANT_ADMIN_SCOPE) or (
        principal.principal_kind == "human" and is_dev_bypass_principal(principal)
    )


def principal_can_administer_agent_resources(principal: AuthenticatedPrincipal | None) -> bool:
    """Agent catalogs accept signed admins or the local developer acting as themselves."""
    if (
        principal is None
        or principal.principal_kind not in {"human", "service"}
        or principal.token_use == "runtime_session"
    ):
        return False
    return principal_has_scope(principal, TENANT_ADMIN_SCOPE) or (
        is_dev_bypass_principal(principal) and principal.identity.subject == DEFAULT_LOCAL_DEV_SUBJECT
    )
