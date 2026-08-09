"""Typed provider contract for shared integration actions and grants.

The provider boundary is deliberately one process-wide implementation. One
action request performs one provider call, and one grant request performs one
provider call regardless of the number of requirements. Registration rejects
duplicates so extension load order cannot silently select a different owner.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any, Protocol, runtime_checkable


class SharedIntegrationProviderError(RuntimeError):
    """Base error for shared integration provider registration and lookup."""


class DuplicateSharedIntegrationProviderError(SharedIntegrationProviderError):
    """Raised when more than one shared integration provider is registered."""


class SharedIntegrationProviderUnavailableError(SharedIntegrationProviderError):
    """Raised when shared integration execution has no configured provider."""


@dataclass(frozen=True, slots=True)
class SharedIntegrationConsumer:
    platform: str
    surface: str


@dataclass(frozen=True, slots=True)
class SharedIntegrationSubject:
    tenant_id: str | None
    user_id: str


@dataclass(frozen=True, slots=True)
class SharedIntegrationActionRequest:
    provider_id: str
    capability: str
    action: str
    payload: dict[str, Any]
    consumer: SharedIntegrationConsumer
    subject: SharedIntegrationSubject
    tool_name: str


@dataclass(frozen=True, slots=True)
class SharedIntegrationActionResult:
    ok: bool
    data: dict[str, Any] | None
    owner_platform: str | None
    error: str | None
    reason_code: str | None


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantRequirement:
    provider_id: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SharedIntegrationCapabilityGrant:
    capability: str
    available: bool
    reason_code: str | None


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrant:
    provider_id: str
    scope: str
    owner_platform: str
    available: bool
    capabilities: tuple[SharedIntegrationCapabilityGrant, ...]
    grant_ref: str | None
    management_url: str | None
    reason_code: str | None


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantRequest:
    requirements: tuple[SharedIntegrationGrantRequirement, ...]
    consumer: SharedIntegrationConsumer
    subject: SharedIntegrationSubject


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantResult:
    grants: tuple[SharedIntegrationGrant, ...]


@runtime_checkable
class SharedIntegrationProvider(Protocol):
    """One owner for shared action execution and grant availability."""

    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult: ...

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult: ...


class SharedIntegrationProviderRegistry:
    """Thread-safe single-provider registry used during extension composition."""

    def __init__(self) -> None:
        self._provider: SharedIntegrationProvider | None = None
        self._lock = threading.RLock()

    def register(self, provider: SharedIntegrationProvider) -> None:
        if not isinstance(provider, SharedIntegrationProvider):
            raise TypeError("shared integration provider must implement execute_action and resolve_grants")
        with self._lock:
            if self._provider is not None:
                raise DuplicateSharedIntegrationProviderError("a shared integration provider is already registered")
            self._provider = provider

    def register_default(self, provider: SharedIntegrationProvider) -> None:
        """Install a built-in fallback only when no extension owns the capability."""
        if not isinstance(provider, SharedIntegrationProvider):
            raise TypeError("shared integration provider must implement execute_action and resolve_grants")
        with self._lock:
            if self._provider is None:
                self._provider = provider

    def require(self) -> SharedIntegrationProvider:
        with self._lock:
            provider = self._provider
        if provider is None:
            raise SharedIntegrationProviderUnavailableError("no shared integration provider is registered")
        return provider

    def snapshot(self) -> SharedIntegrationProvider | None:
        with self._lock:
            return self._provider

    def restore(self, provider: SharedIntegrationProvider | None) -> None:
        with self._lock:
            self._provider = provider


def parse_shared_integration_grant_result(payload: Any) -> SharedIntegrationGrantResult:
    """Validate a provider's grant payload into the shared typed result."""
    if not isinstance(payload, dict):
        raise ValueError("shared integration grant response must be an object")
    grants = payload.get("grants")
    if not isinstance(grants, list):
        raise ValueError("shared integration grant response grants must be a list")
    return SharedIntegrationGrantResult(grants=tuple(_parse_grant(raw_grant) for raw_grant in grants))


def _parse_grant(raw_grant: Any) -> SharedIntegrationGrant:
    if not isinstance(raw_grant, dict):
        raise ValueError("shared integration grant must be an object")
    capabilities_raw = raw_grant.get("capabilities")
    if not isinstance(capabilities_raw, list):
        raise ValueError("shared integration grant capabilities must be a list")
    return SharedIntegrationGrant(
        provider_id=_required_string_field(raw_grant, "providerId"),
        scope=_required_string_field(raw_grant, "scope"),
        owner_platform=_required_string_field(raw_grant, "ownerPlatform"),
        available=_boolean_field(raw_grant, "available"),
        capabilities=tuple(_parse_capability(raw_capability) for raw_capability in capabilities_raw),
        grant_ref=_optional_string_field(raw_grant, "grantRef"),
        management_url=_optional_string_field(raw_grant, "managementUrl"),
        reason_code=_optional_string_field(raw_grant, "reasonCode"),
    )


def _parse_capability(raw_capability: Any) -> SharedIntegrationCapabilityGrant:
    if not isinstance(raw_capability, dict):
        raise ValueError("shared integration capability grant must be an object")
    return SharedIntegrationCapabilityGrant(
        capability=_required_string_field(raw_capability, "capability"),
        available=_boolean_field(raw_capability, "available"),
        reason_code=_optional_string_field(raw_capability, "reasonCode"),
    )


def _required_string_field(payload: dict[str, Any], field_name: str) -> str:
    value = _optional_string_field(payload, field_name)
    if value is None:
        raise ValueError(f"shared integration grant {field_name} must be a non-empty string")
    return value


def _optional_string_field(payload: dict[str, Any], field_name: str) -> str | None:
    value = payload.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"shared integration grant {field_name} must be an exact non-empty string")
    return value


def _boolean_field(payload: dict[str, Any], field_name: str) -> bool:
    value = payload.get(field_name)
    if not isinstance(value, bool):
        raise ValueError(f"shared integration grant {field_name} must be a boolean")
    return value


shared_integration_provider_registry = SharedIntegrationProviderRegistry()


def register_shared_integration_provider(provider: SharedIntegrationProvider) -> None:
    """Register the sole provider for shared integration actions and grants."""
    shared_integration_provider_registry.register(provider)


def require_shared_integration_provider() -> SharedIntegrationProvider:
    """Return the configured provider or fail explicitly."""
    return shared_integration_provider_registry.require()


__all__ = [
    "DuplicateSharedIntegrationProviderError",
    "SharedIntegrationActionRequest",
    "SharedIntegrationActionResult",
    "SharedIntegrationCapabilityGrant",
    "SharedIntegrationConsumer",
    "SharedIntegrationGrant",
    "SharedIntegrationGrantRequest",
    "SharedIntegrationGrantRequirement",
    "SharedIntegrationGrantResult",
    "SharedIntegrationProvider",
    "SharedIntegrationProviderError",
    "SharedIntegrationProviderRegistry",
    "SharedIntegrationProviderUnavailableError",
    "SharedIntegrationSubject",
    "parse_shared_integration_grant_result",
    "register_shared_integration_provider",
    "require_shared_integration_provider",
]
