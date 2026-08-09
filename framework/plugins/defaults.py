"""Built-in plugin providers used when no external extension is installed."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from framework.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath, ScopeRef, TenantMapping
from framework.plugins.registry import DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID, PluginRegistry, plugin_registry

SYNCLY_ADMIN_PROVIDER_ID = "syncly"


class NoopAdminAuthProvider:
    """Default admin-auth provider that does not authenticate external tokens."""

    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None:
        _ = (token, headers, metadata)
        return None


class NoopRuntimeAuthProvider:
    """Default runtime-auth provider that leaves existing AgentFlow auth untouched."""

    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None:
        _ = (token, headers, metadata)
        return None


class EmptyScopeDirectoryProvider:
    """Default scope directory for tenant-only installations."""

    async def list_scope_options(
        self,
        *,
        principal: AuthPrincipal,
        parent: ScopeRef | None = None,
    ) -> Sequence[ScopeOption]:
        _ = (principal, parent)
        return ()


class NoopScopeResolver:
    """Default resolver that has no external hierarchy to resolve."""

    async def resolve_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef,
    ) -> ScopePath | None:
        _ = (principal, scope)
        return None


class NoopTenantMappingProvider:
    """Default tenant mapper for installations without external account mapping."""

    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None:
        _ = (principal, scope)
        return None


def register_default_providers(registry: PluginRegistry = plugin_registry) -> None:
    """Register built-in default/noop providers idempotently."""

    admin_provider = NoopAdminAuthProvider()
    runtime_provider = NoopRuntimeAuthProvider()
    directory_provider = EmptyScopeDirectoryProvider()
    resolver = NoopScopeResolver()
    mapping_provider = NoopTenantMappingProvider()

    for provider_id in (DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID):
        registry.register_admin_auth_provider(provider_id, admin_provider, replace=True)
        registry.register_runtime_auth_provider(provider_id, runtime_provider, replace=True)
        registry.register_scope_directory_provider(provider_id, directory_provider, replace=True)
        registry.register_scope_resolver(provider_id, resolver, replace=True)
        registry.register_tenant_mapping_provider(provider_id, mapping_provider, replace=True)
    # Deprecated startup compatibility alias. Tenant-admin authorization is
    # token-authoritative; selecting this provider never performs a Syncly
    # control-plane lookup. Remove after all deployments stop selecting it.
    registry.register_admin_auth_provider(SYNCLY_ADMIN_PROVIDER_ID, admin_provider, replace=True)


__all__ = [
    "EmptyScopeDirectoryProvider",
    "NoopAdminAuthProvider",
    "NoopRuntimeAuthProvider",
    "NoopScopeResolver",
    "NoopTenantMappingProvider",
    "SYNCLY_ADMIN_PROVIDER_ID",
    "register_default_providers",
]
