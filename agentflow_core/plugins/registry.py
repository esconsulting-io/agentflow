"""Plugin provider registry for AgentFlow extension contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import inspect
import re
import threading
from types import MappingProxyType
from typing import Any, Literal, cast

from agentflow_core.config.settings import DEFAULT_PROVIDER_ID
from agentflow_core.content_sources.registry import ExtensionReport, registering_report
from agentflow_core.plugins.contracts import (
    AuthProvider,
    ConversationScopePolicy,
    MachineTokenMatcher,
    PersonalScopePolicy,
    ResourceDecisionStrategy,
    ScopeDirectoryProvider,
    ScopeResolver,
    TenantMappingProvider,
)
from agentflow_core.plugins.defaults import (
    EmptyScopeDirectoryProvider,
    NoopAuthProvider,
    NoopScopeResolver,
    NoopTenantMappingProvider,
)
from agentflow_core.plugins.scope_levels import validate_scope_levels

ProviderKind = Literal[
    "admin_auth", "machine_auth", "runtime_auth", "scope_directory", "scope_resolver", "tenant_mapping"
]

_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_PROVIDER_PROTOCOLS: dict[ProviderKind, type[Any]] = {
    "admin_auth": AuthProvider,
    "machine_auth": AuthProvider,
    "runtime_auth": AuthProvider,
    "scope_directory": ScopeDirectoryProvider,
    "scope_resolver": ScopeResolver,
    "tenant_mapping": TenantMappingProvider,
}


def _report_provider(report: ExtensionReport, kind: str, provider_id: str, provider: object) -> None:
    report.add("provider", f"{kind}/{provider_id}")
    if kind != "scope_resolver":
        return
    owner = type(provider).__name__
    try:
        for policy in (ConversationScopePolicy, PersonalScopePolicy):
            if isinstance(provider, policy):
                continue
            for method in policy.__abstractmethods__:
                member = inspect.getattr_static(provider, method, None)
                if callable(member) or isinstance(member, classmethod):
                    report.unused.add(
                        f"{owner}.{method} is ignored. Inherit {policy.__name__} on the resolver to apply this rule."
                    )
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: provider exceptions may contain private settings
    except Exception as exc:  # noqa: BLE001 - tolerate arbitrary provider properties
        report.unused.add(f"{owner} declarations are unreadable ({type(exc).__name__}). Check provider methods.")


def machine_token_matcher(provider: AuthProvider) -> MachineTokenMatcher | None:
    """Return the machine provider as a token matcher, or ``None`` when it does not define ``supports``."""
    return cast(MachineTokenMatcher, provider) if hasattr(provider, "supports") else None


def _validate_machine_token_matcher(provider_id: str, provider: AuthProvider) -> None:
    """Refuse a ``supports`` that could never return a bool: every request would fail with 503 instead."""
    matcher = machine_token_matcher(provider)
    if matcher is None:
        return
    supports = matcher.supports
    if not callable(supports):
        raise InvalidPluginProviderError(f"machine_auth provider {provider_id!r}: supports must be a method")
    if inspect.iscoroutinefunction(supports) or inspect.iscoroutinefunction(type(supports).__call__):
        raise InvalidPluginProviderError(
            f"machine_auth provider {provider_id!r}: supports must be synchronous, not async def"
        )
    try:
        inspect.signature(supports).bind(token="", unverified_claims=None)
    except (TypeError, ValueError) as exc:
        raise InvalidPluginProviderError(
            f"machine_auth provider {provider_id!r}: supports must accept the keyword arguments token and "
            "unverified_claims"
        ) from exc


def is_builtin_provider(provider_id: str) -> bool:
    """Return whether ``provider_id`` selects the built-in provider that has no external behaviour."""
    return provider_id == DEFAULT_PROVIDER_ID


class PluginRegistryError(RuntimeError):
    """Base class for plugin registry errors."""


class DuplicatePluginProviderError(PluginRegistryError):
    """Raised when a provider id is registered twice for the same kind."""


class PluginProviderNotFoundError(PluginRegistryError):
    """Raised when a configured provider id is not available.

    With ``setting``, the message names that variable instead of the id: startup errors never repeat a rejected value.
    """

    def __init__(
        self, *, kind: ProviderKind, provider_id: str, available: tuple[str, ...], setting: str | None = None
    ) -> None:
        available_text = ", ".join(available) if available else "none"
        provider = f"Configured {kind} provider {provider_id!r}" if setting is None else f"The provider in {setting}"
        super().__init__(f"{provider} is not registered. Available {kind} providers: {available_text}.")
        self.kind = kind
        self.provider_id = provider_id
        self.available = available


class InvalidPluginProviderError(PluginRegistryError):
    """Raised when a provider registration violates the registry contract."""


@dataclass(frozen=True, slots=True)
class PluginProviderSelection:
    """Configured provider ids used to validate startup wiring."""

    admin_auth_provider: str = DEFAULT_PROVIDER_ID
    machine_auth_provider: str = DEFAULT_PROVIDER_ID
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
            "machine_auth": {},
            "runtime_auth": {},
            "scope_directory": {},
            "scope_resolver": {},
            "tenant_mapping": {},
        }
        self._lock = threading.RLock()
        auth_provider = NoopAuthProvider()
        self.register_provider("admin_auth", DEFAULT_PROVIDER_ID, auth_provider)
        self.register_provider("machine_auth", DEFAULT_PROVIDER_ID, auth_provider)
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

        report = registering_report.get()
        if kind == "scope_directory":
            validate_scope_levels(provider_id, provider, report=report)
        elif kind == "machine_auth":
            _validate_machine_token_matcher(provider_id, cast(AuthProvider, provider))

        with self._lock:
            providers = self._providers[kind]
            if provider_id in providers:
                raise DuplicatePluginProviderError(f"{kind} provider {provider_id!r} is already registered")
            providers[provider_id] = provider
        if report is not None:
            _report_provider(report, kind, provider_id, provider)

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

    def validate_provider_selection(self, selection: PluginProviderSelection) -> None:
        selected: dict[ProviderKind, str] = {
            "admin_auth": selection.admin_auth_provider,
            "machine_auth": selection.machine_auth_provider,
            "runtime_auth": selection.runtime_auth_provider,
            "scope_directory": selection.scope_directory_provider,
            "scope_resolver": selection.scope_resolver_provider,
            "tenant_mapping": selection.tenant_mapping_provider,
        }
        with self._lock:
            for kind, provider_id in selected.items():
                if provider_id not in self._providers[kind]:
                    raise PluginProviderNotFoundError(
                        kind=kind,
                        provider_id=provider_id,
                        available=tuple(sorted(self._providers[kind])),
                        setting=f"AGENTFLOW_{kind.upper()}_PROVIDER",
                    )
        machine_auth_provider = self.get_machine_auth_provider(selection.machine_auth_provider)
        if (
            not is_builtin_provider(selection.admin_auth_provider)
            and not is_builtin_provider(selection.machine_auth_provider)
            and machine_token_matcher(machine_auth_provider) is None
        ):
            raise InvalidPluginProviderError(
                f"AGENTFLOW_ADMIN_AUTH_PROVIDER={selection.admin_auth_provider!r} and "
                f"AGENTFLOW_MACHINE_AUTH_PROVIDER={selection.machine_auth_provider!r} are both extension providers, so "
                "the machine provider must define supports() to say which tokens are its own."
            )

    def get_admin_auth_provider(self, provider_id: str) -> AuthProvider:
        return cast(AuthProvider, self.get_provider("admin_auth", provider_id))

    def get_machine_auth_provider(self, provider_id: str) -> AuthProvider:
        return cast(AuthProvider, self.get_provider("machine_auth", provider_id))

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
        "branding": "configuration",
        "memory_policy": "configuration",
    }
)


_TERMINAL_SCOPED_RESOURCE_REMOVALS = frozenset({"knowledge_base"})


def scoped_resource_remove_is_terminal(resource_type: str) -> bool:
    """A resource's inherited removal cannot be undone by a descendant binding."""
    return resource_type in _TERMINAL_SCOPED_RESOURCE_REMOVALS


def scoped_resource_strategy(resource_type: str) -> ResourceDecisionStrategy | None:
    """Return the policy strategy for an exact resource type, or ``None`` when it has none."""
    return SCOPED_RESOURCE_STRATEGIES.get(resource_type)


def register_admin_auth_provider(provider_id: str, provider: AuthProvider) -> None:
    plugin_registry.register_provider("admin_auth", provider_id, provider)


def register_machine_auth_provider(provider_id: str, provider: AuthProvider) -> None:
    plugin_registry.register_provider("machine_auth", provider_id, provider)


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
    "machine_token_matcher",
    "plugin_registry",
    "register_admin_auth_provider",
    "register_machine_auth_provider",
    "register_runtime_auth_provider",
    "register_scope_directory_provider",
    "register_scope_resolver",
    "register_tenant_mapping_provider",
    "scoped_resource_strategy",
]
