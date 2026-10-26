"""Plugin provider registry for AgentFlow extension contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
import threading
from typing import Any, Literal, Protocol, cast

from framework.plugins.contracts import (
    AdminAuthProvider,
    RuntimeAuthProvider,
    ScopeDirectoryProvider,
    ScopedResourceStrategy,
    ScopeResolver,
    TenantMappingProvider,
)

ProviderKind = Literal["admin_auth", "runtime_auth", "scope_directory", "scope_resolver", "tenant_mapping"]

DEFAULT_PROVIDER_ID = "default"
NOOP_PROVIDER_ID = "noop"
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_PROVIDER_PROTOCOLS: dict[ProviderKind, type[Any]] = {
    "admin_auth": AdminAuthProvider,
    "runtime_auth": RuntimeAuthProvider,
    "scope_directory": ScopeDirectoryProvider,
    "scope_resolver": ScopeResolver,
    "tenant_mapping": TenantMappingProvider,
}


class PluginRegistryError(RuntimeError):
    """Base class for plugin registry errors."""


class DuplicatePluginProviderError(PluginRegistryError):
    """Raised when a provider id is registered twice for the same kind."""


class PluginProviderNotFoundError(PluginRegistryError):
    """Raised when a configured provider id is not available."""

    def __init__(self, *, kind: ProviderKind, provider_id: str, available: tuple[str, ...]) -> None:
        available_text = ", ".join(available) if available else "none"
        super().__init__(
            f"Configured {kind} provider {provider_id!r} is not registered. "
            f"Available {kind} providers: {available_text}."
        )
        self.kind = kind
        self.provider_id = provider_id
        self.available = available


class InvalidPluginProviderError(PluginRegistryError):
    """Raised when a provider registration violates the registry contract."""


class PluginProviderSelectionProtocol(Protocol):
    @property
    def admin_auth_provider(self) -> str: ...

    @property
    def runtime_auth_provider(self) -> str: ...

    @property
    def scope_directory_provider(self) -> str: ...

    @property
    def scope_resolver_provider(self) -> str: ...

    @property
    def tenant_mapping_provider(self) -> str: ...


@dataclass(frozen=True, slots=True)
class PluginProviderSelection:
    """Configured provider ids used to validate startup wiring."""

    admin_auth_provider: str = DEFAULT_PROVIDER_ID
    runtime_auth_provider: str = DEFAULT_PROVIDER_ID
    scope_directory_provider: str = DEFAULT_PROVIDER_ID
    scope_resolver_provider: str = DEFAULT_PROVIDER_ID
    tenant_mapping_provider: str = DEFAULT_PROVIDER_ID


def _normalize_provider_id(provider_id: str) -> str:
    if not isinstance(provider_id, str):
        raise InvalidPluginProviderError("provider_id must be a string")
    normalized = provider_id.strip()
    if not normalized:
        raise InvalidPluginProviderError("provider_id cannot be empty")
    if not _PROVIDER_ID_RE.fullmatch(normalized):
        raise InvalidPluginProviderError(
            f"Invalid provider_id {provider_id!r}. Use letters, digits, underscore, dash, dot, or colon."
        )
    return normalized


class PluginRegistry:
    """Deterministic in-memory registry for extension providers."""

    def __init__(self) -> None:
        self._providers: dict[ProviderKind, dict[str, Any]] = {
            "admin_auth": {},
            "runtime_auth": {},
            "scope_directory": {},
            "scope_resolver": {},
            "tenant_mapping": {},
        }
        self._lock = threading.RLock()

    def clear(self) -> None:
        """Clear all registered providers.

        This is primarily useful in tests and local reload flows. Production
        startup should call the default-provider registration immediately after
        clearing so the registry never remains empty.
        """
        with self._lock:
            for providers in self._providers.values():
                providers.clear()

    def register_provider(
        self,
        kind: ProviderKind,
        provider_id: str,
        provider: object,
        *,
        replace: bool = False,
    ) -> None:
        normalized_id = _normalize_provider_id(provider_id)
        if provider is None:
            raise InvalidPluginProviderError(f"{kind} provider {normalized_id!r} cannot be None")
        provider_protocol = _PROVIDER_PROTOCOLS[kind]
        if not isinstance(provider, provider_protocol):
            raise InvalidPluginProviderError(
                f"{kind} provider {normalized_id!r} must implement {provider_protocol.__name__}"
            )

        with self._lock:
            providers = self._providers[kind]
            if normalized_id in providers and providers[normalized_id] is provider:
                return
            if normalized_id in providers and not replace:
                raise DuplicatePluginProviderError(f"{kind} provider {normalized_id!r} is already registered")
            providers[normalized_id] = provider

    def get_provider(self, kind: ProviderKind, provider_id: str) -> object:
        normalized_id = _normalize_provider_id(provider_id)
        with self._lock:
            provider = self._providers[kind].get(normalized_id)
            if provider is not None:
                return provider
            raise PluginProviderNotFoundError(
                kind=kind,
                provider_id=normalized_id,
                available=tuple(sorted(self._providers[kind])),
            )

    def list_provider_ids(self, kind: ProviderKind) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._providers[kind]))

    def providers_by_kind(self) -> dict[ProviderKind, tuple[str, ...]]:
        with self._lock:
            return {kind: tuple(sorted(providers)) for kind, providers in self._providers.items()}

    def validate_provider_selection(self, selection: PluginProviderSelectionProtocol) -> None:
        self.get_admin_auth_provider(selection.admin_auth_provider)
        self.get_runtime_auth_provider(selection.runtime_auth_provider)
        self.get_scope_directory_provider(selection.scope_directory_provider)
        self.get_scope_resolver(selection.scope_resolver_provider)
        self.get_tenant_mapping_provider(selection.tenant_mapping_provider)

    def register_admin_auth_provider(
        self,
        provider_id: str,
        provider: AdminAuthProvider,
        *,
        replace: bool = False,
    ) -> None:
        self.register_provider("admin_auth", provider_id, provider, replace=replace)

    def register_runtime_auth_provider(
        self,
        provider_id: str,
        provider: RuntimeAuthProvider,
        *,
        replace: bool = False,
    ) -> None:
        self.register_provider("runtime_auth", provider_id, provider, replace=replace)

    def register_scope_directory_provider(
        self,
        provider_id: str,
        provider: ScopeDirectoryProvider,
        *,
        replace: bool = False,
    ) -> None:
        self.register_provider("scope_directory", provider_id, provider, replace=replace)

    def register_scope_resolver(
        self,
        provider_id: str,
        provider: ScopeResolver,
        *,
        replace: bool = False,
    ) -> None:
        self.register_provider("scope_resolver", provider_id, provider, replace=replace)

    def register_tenant_mapping_provider(
        self,
        provider_id: str,
        provider: TenantMappingProvider,
        *,
        replace: bool = False,
    ) -> None:
        self.register_provider("tenant_mapping", provider_id, provider, replace=replace)

    def get_admin_auth_provider(self, provider_id: str) -> AdminAuthProvider:
        return cast(AdminAuthProvider, self.get_provider("admin_auth", provider_id))

    def get_runtime_auth_provider(self, provider_id: str) -> RuntimeAuthProvider:
        return cast(RuntimeAuthProvider, self.get_provider("runtime_auth", provider_id))

    def get_scope_directory_provider(self, provider_id: str) -> ScopeDirectoryProvider:
        return cast(ScopeDirectoryProvider, self.get_provider("scope_directory", provider_id))

    def get_scope_resolver(self, provider_id: str) -> ScopeResolver:
        return cast(ScopeResolver, self.get_provider("scope_resolver", provider_id))

    def get_tenant_mapping_provider(self, provider_id: str) -> TenantMappingProvider:
        return cast(TenantMappingProvider, self.get_provider("tenant_mapping", provider_id))

    def snapshot(self) -> Mapping[ProviderKind, Mapping[str, object]]:
        """Return a shallow snapshot of registered providers for tests."""
        with self._lock:
            return {kind: dict(providers) for kind, providers in self._providers.items()}

    def restore(self, snapshot: Mapping[ProviderKind, Mapping[str, object]]) -> None:
        """Restore a snapshot produced by ``snapshot``."""
        with self._lock:
            for kind in self._providers:
                self._providers[kind].clear()
                self._providers[kind].update(snapshot.get(kind, {}))


plugin_registry = PluginRegistry()


class ScopedResourceStrategyRegistry:
    """Deterministic registry for provider-neutral scoped resource semantics."""

    def __init__(self) -> None:
        self._strategies: dict[str, ScopedResourceStrategy] = {}
        self._lock = threading.RLock()

    def register(self, strategy: ScopedResourceStrategy) -> None:
        with self._lock:
            existing = self._strategies.get(strategy.resource_type)
            if existing is not None and existing != strategy:
                raise DuplicatePluginProviderError(
                    f"scoped resource strategy {strategy.resource_type!r} is already registered"
                )
            self._strategies[strategy.resource_type] = strategy

    def get(self, resource_type: str) -> ScopedResourceStrategy | None:
        normalized = resource_type.strip().lower()
        with self._lock:
            return self._strategies.get(normalized)

    def list(self) -> tuple[ScopedResourceStrategy, ...]:
        with self._lock:
            return tuple(self._strategies[key] for key in sorted(self._strategies))


scoped_resource_strategy_registry = ScopedResourceStrategyRegistry()
for _resource_type, _strategy in {
    "tool": "enablement",
    "mcp_server": "enablement",
    "integration": "enablement",
    "guardrail": "enablement",
    "agent": "enablement",
    "sub_agent": "enablement",
    "knowledge_base": "catalog",
    "artifact_type": "catalog",
    "skill": "catalog",
    "managed_file": "partitioned",
    "wiki": "partitioned",
    "branding": "configuration",
    "memory_policy": "configuration",
}.items():
    scoped_resource_strategy_registry.register(ScopedResourceStrategy(resource_type=_resource_type, strategy=_strategy))


def register_admin_auth_provider(provider_id: str, provider: AdminAuthProvider, *, replace: bool = False) -> None:
    plugin_registry.register_admin_auth_provider(provider_id, provider, replace=replace)


def register_runtime_auth_provider(provider_id: str, provider: RuntimeAuthProvider, *, replace: bool = False) -> None:
    plugin_registry.register_runtime_auth_provider(provider_id, provider, replace=replace)


def register_scope_directory_provider(
    provider_id: str,
    provider: ScopeDirectoryProvider,
    *,
    replace: bool = False,
) -> None:
    plugin_registry.register_scope_directory_provider(provider_id, provider, replace=replace)


def register_scope_resolver(provider_id: str, provider: ScopeResolver, *, replace: bool = False) -> None:
    plugin_registry.register_scope_resolver(provider_id, provider, replace=replace)


def register_tenant_mapping_provider(
    provider_id: str,
    provider: TenantMappingProvider,
    *,
    replace: bool = False,
) -> None:
    plugin_registry.register_tenant_mapping_provider(provider_id, provider, replace=replace)


__all__ = [
    "DEFAULT_PROVIDER_ID",
    "NOOP_PROVIDER_ID",
    "DuplicatePluginProviderError",
    "InvalidPluginProviderError",
    "PluginProviderNotFoundError",
    "PluginProviderSelection",
    "PluginRegistry",
    "PluginRegistryError",
    "ProviderKind",
    "ScopedResourceStrategyRegistry",
    "plugin_registry",
    "scoped_resource_strategy_registry",
    "register_admin_auth_provider",
    "register_runtime_auth_provider",
    "register_scope_directory_provider",
    "register_scope_resolver",
    "register_tenant_mapping_provider",
]
