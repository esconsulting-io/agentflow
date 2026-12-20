"""Northwind's static plant directory. Authentication belongs to the host."""

from typing import Literal

from framework.extensions import (
    AgentFlowExtension,
    AuthPrincipal,
    ConversationScopePolicy,
    PersonalScopePolicy,
    ScopeLevel,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping,
    register_scope_directory_provider,
    register_scope_resolver,
    register_tenant_mapping_provider,
)
from framework.extensions.api.persistence import get_current_tenant

TENANT = "northwind"
PROVIDER = "northwind"


def place(kind: str, name: str, parent: ScopeOption | None = None) -> ScopeOption:
    return ScopeOption(
        ref=ScopeRef(provider=PROVIDER, scope_type=kind, scope_id=name.lower()),
        display_name=name,
        parent_ref=parent.ref if parent else None,
    )


EUROPE = place("region", "Europe")
AMERICAS = place("region", "Americas")
LYON = ScopePath(segments=(EUROPE, place("plant", "Lyon", EUROPE)))
TURIN = ScopePath(segments=(EUROPE, place("plant", "Turin", EUROPE)))
AUSTIN = ScopePath(segments=(AMERICAS, place("plant", "Austin", AMERICAS)))
PLANTS = (LYON, TURIN, AUSTIN)
# Key grants by verified identity, never by email or display name.
GRANTS = {
    ("agentflow-test", "https://identity.agentflow.test", "ana"): LYON,
    ("agentflow-test", "https://identity.agentflow.test", "sam"): AUSTIN,
}


def granted_path(principal: AuthPrincipal) -> ScopePath | None:
    if principal.principal_type != "user" or principal.tenant_name != TENANT:
        return None
    return GRANTS.get((principal.provider, principal.issuer, principal.subject))


class Northwind(ConversationScopePolicy, PersonalScopePolicy):
    scope_levels = (
        ScopeLevel("region", "Region", can_enter=False),
        ScopeLevel("plant", "Plant", parent="region", can_enter=True),
    )

    async def list_scope_options(
        self, *, principal: AuthPrincipal, parent: ScopeRef | None = None
    ) -> list[ScopeOption]:
        path = granted_path(principal)
        if path is None or get_current_tenant() != TENANT:
            return []
        # Sam can browse through the Americas to Austin. Only the directory option is disabled.
        if parent is None and path == AUSTIN:
            return [AMERICAS.model_copy(update={"disabled": True})]
        return [item for item in path.segments if item.parent_ref == parent]

    async def resolve_tenant_mapping(
        self, *, principal: AuthPrincipal, scope: ScopeRef | None = None
    ) -> TenantMapping | None:
        # Core checks the root mapping too. Mapping a region does not authorize entry.
        path = granted_path(principal)
        if path is None or scope is None or not any(item.ref == scope for item in path.segments):
            return None
        return TenantMapping(provider=PROVIDER, scope=scope, tenant_name=TENANT)

    async def resolve_scope_path(self, *, principal: AuthPrincipal, scope: ScopeRef) -> ScopePath:
        path = granted_path(principal)
        if path is None or scope != path.leaf:
            raise ValueError("Plant access denied")
        return path

    async def resolve_validated_scope_path(self, *, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> ScopePath:
        granted = granted_path(principal)
        if granted is None or path != tuple(item.ref for item in granted.segments):
            raise ValueError("Plant path denied")
        return granted

    def conversation_read_scope(self, *, path: ScopePath) -> Literal["exact"]:
        if path not in PLANTS:
            raise PermissionError
        return "exact"

    def authorize_personal_scope(self, *, principal: AuthPrincipal, scope: ScopeRef, is_tenant_admin: bool) -> None:
        del is_tenant_admin  # Even admins need a plant grant.
        path = granted_path(principal)
        if path is None or scope != path.leaf:
            raise PermissionError

    def require_personal_scope_partition(self, *, scope: ScopeRef) -> None:
        if not any(path.leaf == scope for path in PLANTS):
            raise PermissionError


def register() -> None:
    directory = Northwind()
    register_scope_directory_provider(PROVIDER, directory)
    register_scope_resolver(PROVIDER, directory)
    register_tenant_mapping_provider(PROVIDER, directory)


extension = AgentFlowExtension(id="northwind-extension", version="0.1.0", register=register)
