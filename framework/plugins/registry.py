"""Plugin provider registry for AgentFlow extension contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
import threading
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast

from framework.plugins.contracts import (
    AuthProvider,
    ResourceDecisionStrategy,
    ScopeDirectoryProvider,
    ScopeResolver,
    TenantMappingProvider,
)
from framework.plugins.defaults import (
    EmptyScopeDirectoryProvider,
    NoopAuthProvider,
    NoopScopeResolver,
    NoopTenantMappingProvider,
)

ProviderKind = Literal["admin_auth", "runtime_auth", "scope_directory", "scope_resolver", "tenant_mapping"]

DEFAULT_PROVIDER_ID = "default"
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_PROVIDER_PROTOCOLS: dict[ProviderKind, type[Any]] = {
    "admin_auth": AuthProvider,
    "runtime_auth": AuthProvider,
    "scope_directory": ScopeDirectoryProvider,
    "scope_resolver": ScopeResolver,
    "tenant_mapping": TenantMappingProvider,
}


def is_builtin_provider(provider_id: str) -> bool:
    """Return whether ``provider_id`` selects the built-in provider that has no external behaviour."""
    return provider_id == DEFAULT_PROVIDER_ID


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


def _validate_provider_id(provider_id: str) -> None:
    if not isinstance(provider_id, str) or not _PROVIDER_ID_RE.fullmatch(provider_id):
        raise InvalidPluginProviderError(
            f"Invalid provider_id {provider_id!r}. Start with a letter or digit and use only letters, digits, "
            "underscore, dash, dot, or colon."
        )


class PluginRegistry:
    """Deterministic in-memory registry for extension providers.

    Every registry starts with the built-in providers registered under
    ``DEFAULT_PROVIDER_ID`` for each kind.
    """

    def __init__(self) -> None:
        self._providers: dict[ProviderKind, dict[str, Any]] = {
            "admin_auth": {},
            "runtime_auth": {},
            "scope_directory": {},
            "scope_resolver": {},
            "tenant_mapping": {},
        }
        self._lock = threading.RLock()
        auth_provider = NoopAuthProvider()
        self.register_provider("admin_auth", DEFAULT_PROVIDER_ID, auth_provider)
        self.register_provider("runtime_auth", DEFAULT_PROVIDER_ID, auth_provider)
        self.register_provider("scope_directory", DEFAULT_PROVIDER_ID, EmptyScopeDirectoryProvider())
        self.register_provider("scope_resolver", DEFAULT_PROVIDER_ID, NoopScopeResolver())
        self.register_provider("tenant_mapping", DEFAULT_PROVIDER_ID, NoopTenantMappingProvider())

    def register_provider(self, kind: ProviderKind, provider_id: str, provider: object) -> None:
        _validate_provider_id(provider_id)
        if provider is None:
            raise InvalidPluginProviderError(f"{kind} provider {provider_id!r} cannot be None")
        provider_protocol = _PROVIDER_PROTOCOLS[kind]
        if not isinstance(provider, provider_protocol):
            raise InvalidPluginProviderError(
                f"{kind} provider {provider_id!r} must implement {provider_protocol.__name__}"
            )

        with self._lock:
            providers = self._providers[kind]
            if provider_id in providers:
                raise DuplicatePluginProviderError(f"{kind} provider {provider_id!r} is already registered")
            providers[provider_id] = provider

    def get_provider(self, kind: ProviderKind, provider_id: str) -> object:
        _validate_provider_id(provider_id)
        with self._lock:
            provider = self._providers[kind].get(provider_id)
            if provider is not None:
                return provider
            raise PluginProviderNotFoundError(
                kind=kind,
                provider_id=provider_id,
                available=tuple(sorted(self._providers[kind])),
            )

    def validate_provider_selection(self, selection: PluginProviderSelectionProtocol) -> None:
        self.get_admin_auth_provider(selection.admin_auth_provider)
        self.get_runtime_auth_provider(selection.runtime_auth_provider)
        self.get_scope_directory_provider(selection.scope_directory_provider)
        self.get_scope_resolver(selection.scope_resolver_provider)
        self.get_tenant_mapping_provider(selection.tenant_mapping_provider)

    def get_admin_auth_provider(self, provider_id: str) -> AuthProvider:
        return cast(AuthProvider, self.get_provider("admin_auth", provider_id))

    def get_runtime_auth_provider(self, provider_id: str) -> AuthProvider:
        return cast(AuthProvider, self.get_provider("runtime_auth", provider_id))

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

#: Provider-neutral policy strategy for each scoped resource type.
SCOPED_RESOURCE_STRATEGIES: Mapping[str, ResourceDecisionStrategy] = MappingProxyType(
    {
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
    }
)


def scoped_resource_strategy(resource_type: str) -> ResourceDecisionStrategy | None:
    """Return the policy strategy for an exact resource type, or ``None`` when it has none."""
    return SCOPED_RESOURCE_STRATEGIES.get(resource_type)


def register_admin_auth_provider(provider_id: str, provider: AuthProvider) -> None:
    plugin_registry.register_provider("admin_auth", provider_id, provider)


def register_runtime_auth_provider(provider_id: str, provider: AuthProvider) -> None:
    plugin_registry.register_provider("runtime_auth", provider_id, provider)


def register_scope_directory_provider(provider_id: str, provider: ScopeDirectoryProvider) -> None:
    plugin_registry.register_provider("scope_directory", provider_id, provider)


def register_scope_resolver(provider_id: str, provider: ScopeResolver) -> None:
    plugin_registry.register_provider("scope_resolver", provider_id, provider)


def register_tenant_mapping_provider(provider_id: str, provider: TenantMappingProvider) -> None:
    plugin_registry.register_provider("tenant_mapping", provider_id, provider)


__all__ = [
    "DEFAULT_PROVIDER_ID",
    "SCOPED_RESOURCE_STRATEGIES",
    "DuplicatePluginProviderError",
    "InvalidPluginProviderError",
    "PluginProviderNotFoundError",
    "PluginProviderSelection",
    "PluginRegistry",
    "PluginRegistryError",
    "ProviderKind",
    "is_builtin_provider",
    "plugin_registry",
    "register_admin_auth_provider",
    "register_runtime_auth_provider",
    "register_scope_directory_provider",
    "register_scope_resolver",
    "register_tenant_mapping_provider",
    "scoped_resource_strategy",
]
