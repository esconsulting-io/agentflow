"""Signed tenant-administration authority shared by API admission and framework data access."""

from agentflow_core.config.settings import settings
from agentflow_core.identity.principal import (
    DEFAULT_LOCAL_DEV_SUBJECT,
    LOCAL_DEV_ISSUER,
    LOCAL_DEV_PROVIDER,
    AuthenticatedPrincipal,
)

TENANT_ADMIN_SCOPE = "agentflow:admin"

AGENT_CONFIGURATION_DENIED_MESSAGE = "Only the agent's creator or a tenant admin can change this agent."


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


def principal_is_chat_only(principal: AuthenticatedPrincipal) -> bool:
    """A user who is not a tenant admin, in a tenant listed in ``AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS``.

    Machine credentials are issued by an operator and keep their own scopes.
    """
    chat_only_tenants = settings.AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS
    return (
        bool(chat_only_tenants)
        and principal.tenant_name in chat_only_tenants
        and principal.principal_kind != "service"
        and not principal_is_tenant_admin(principal)
    )


def principal_can_administer_agent_resources(principal: AuthenticatedPrincipal | None) -> bool:
    """Agent catalogs accept signed admins or the local developer acting as themselves."""
    if principal is None or principal.principal_kind not in {"human", "service"} or principal.is_runtime_session:
        return False
    return principal_has_scope(principal, TENANT_ADMIN_SCOPE) or (
        is_dev_bypass_principal(principal) and principal.identity.subject == DEFAULT_LOCAL_DEV_SUBJECT
    )


def principal_is_signed_in_member(principal: AuthenticatedPrincipal | None) -> bool:
    """A user acting directly: never a machine, auth-service or runtime-session principal."""
    return principal is not None and principal.principal_kind == "human" and not principal.is_runtime_session


def principal_can_author_agent_resources(principal: AuthenticatedPrincipal | None) -> bool:
    """Who may create agents and custom tools: any signed-in user acting directly, or an agent-resource admin."""
    return principal_is_signed_in_member(principal) or principal_can_administer_agent_resources(principal)


def resource_is_owned_by(created_by_user_id: str | None, user_id: str | None) -> bool:
    """Whether ``user_id`` created the resource; code-defined resources have no creator and are owned by nobody."""
    return created_by_user_id is not None and user_id is not None and created_by_user_id == user_id


def principal_can_change_owned_resource(
    principal: AuthenticatedPrincipal | None, created_by_user_id: str | None
) -> bool:
    """The owner rule for agents and custom tools: an agent-resource admin changes every one, and a signed-in user
    acting directly changes the ones they created."""
    if principal_can_administer_agent_resources(principal):
        return True
    return principal_is_signed_in_member(principal) and resource_is_owned_by(
        created_by_user_id, principal.user_id if principal is not None else None
    )


def principal_can_see_tool(
    principal: AuthenticatedPrincipal | None, *, available: bool, is_public: bool, created_by_user_id: str | None
) -> bool:
    """Agent-resource admins see every tool and a signed-in user sees every tool they created, available or not;
    anyone else sees the available tools shared with the workspace."""
    if principal_can_administer_agent_resources(principal):
        return True
    if principal_is_signed_in_member(principal) and resource_is_owned_by(
        created_by_user_id, principal.user_id if principal is not None else None
    ):
        return True
    return available and is_public
