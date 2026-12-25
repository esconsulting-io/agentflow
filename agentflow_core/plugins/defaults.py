"""Built-in plugin providers used when no external extension is installed."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentflow_core.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath, ScopeRef, TenantMapping


class NoopAuthProvider:
    """Built-in admin, machine and runtime auth provider that authenticates no external token."""

    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None:
        return None


class EmptyScopeDirectoryProvider:
    """Built-in scope directory for tenant-only installations."""

    async def list_scope_options(
        self,
        *,
        principal: AuthPrincipal,
        parent: ScopeRef | None = None,
    ) -> Sequence[ScopeOption]:
        return ()


class NoopScopeResolver:
    """Built-in resolver that has no external hierarchy to resolve."""

    async def resolve_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef,
    ) -> ScopePath | None:
        return None


class NoopTenantMappingProvider:
    """Built-in tenant mapper for installations without external account mapping."""

    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None:
        return None


__all__ = [
    "EmptyScopeDirectoryProvider",
    "NoopAuthProvider",
    "NoopScopeResolver",
    "NoopTenantMappingProvider",
]
