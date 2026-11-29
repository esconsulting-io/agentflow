"""Typed provider contract for shared integration actions and grants.

The provider boundary is deliberately one process-wide implementation. One
action request performs one provider call, and one grant request performs one
provider call regardless of the number of requirements. Registration rejects
duplicates so extension load order cannot silently select a different owner.

The provider answers availability and executes host-owned actions; it never
returns provider credentials.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from framework.utils.single_provider import SingleProviderRegistry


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


class SharedIntegrationGrantReason(StrEnum):
    """Why the host cannot grant one requested capability to the requester."""

    NOT_CONNECTED = "not_connected"
    NEEDS_REAUTH = "needs_reauth"
    SCOPE_MISSING = "scope_missing"
    POLICY_DENIED = "policy_denied"
    PROVIDER_DISABLED = "provider_disabled"


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantRequirement:
    provider_id: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SharedIntegrationCapabilityGrant:
    """A granted capability has no reason; a denied capability has exactly one."""

    capability: str
    reason_code: SharedIntegrationGrantReason | None

    def __post_init__(self) -> None:
        if self.reason_code is not None and not isinstance(self.reason_code, SharedIntegrationGrantReason):
            raise TypeError("shared integration capability reason_code must be a SharedIntegrationGrantReason")

    @property
    def available(self) -> bool:
        return self.reason_code is None


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrant:
    provider_id: str
    scope: str
    owner_platform: str
    capabilities: tuple[SharedIntegrationCapabilityGrant, ...]
    grant_ref: str | None
    management_url: str | None

    def capability(self, capability: str) -> SharedIntegrationCapabilityGrant:
        """The answer for one requested capability; a validated grant answers every requested one."""
        for item in self.capabilities:
            if item.capability == capability:
                return item
        raise KeyError(f"shared integration grant {self.provider_id!r} has no answer for {capability!r}")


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


class SharedIntegrationProviderRegistry(SingleProviderRegistry[SharedIntegrationProvider]):
    """Thread-safe single-provider registry used during extension composition."""

    def _check(self, provider: object) -> None:
        if not isinstance(provider, SharedIntegrationProvider):
            raise TypeError("shared integration provider must implement execute_action and resolve_grants")

    def _duplicate_error(self) -> Exception:
        return DuplicateSharedIntegrationProviderError("a shared integration provider is already registered")

    def require(self) -> SharedIntegrationProvider:
        provider = self.get()
        if provider is None:
            raise SharedIntegrationProviderUnavailableError("no shared integration provider is registered")
        return provider


def parse_shared_integration_grant_result(payload: Any) -> SharedIntegrationGrantResult:
    """Validate a provider's wire grant payload into the shared typed result."""
    if not isinstance(payload, dict):
        raise ValueError("shared integration grant response must be an object")
    grants = payload.get("grants")
    if not isinstance(grants, list):
        raise ValueError("shared integration grant response grants must be a list")
    return SharedIntegrationGrantResult(grants=tuple(_parse_grant(raw_grant) for raw_grant in grants))


def validate_shared_integration_grant_result(
    request: SharedIntegrationGrantRequest,
    result: SharedIntegrationGrantResult,
) -> SharedIntegrationGrantResult:
    """Require exactly one grant per requested provider answering exactly its requested capabilities."""
    if not isinstance(result, SharedIntegrationGrantResult):
        raise ValueError("shared integration provider must return a SharedIntegrationGrantResult")
    requested = {requirement.provider_id: set(requirement.capabilities) for requirement in request.requirements}
    answered: dict[str, set[str]] = {}
    for grant in result.grants:
        if grant.provider_id in answered:
            raise ValueError(f"shared integration provider answered {grant.provider_id!r} twice")
        capabilities = [item.capability for item in grant.capabilities]
        if len(capabilities) != len(set(capabilities)):
            raise ValueError(f"shared integration provider answered a {grant.provider_id!r} capability twice")
        answered[grant.provider_id] = set(capabilities)
    if answered != requested:
        raise ValueError(
            "shared integration provider grants must answer exactly the requested providers and capabilities"
        )
    return result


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
        capabilities=tuple(_parse_capability(raw_capability) for raw_capability in capabilities_raw),
        grant_ref=_optional_string_field(raw_grant, "grantRef"),
        management_url=_optional_string_field(raw_grant, "managementUrl"),
    )


def _parse_capability(raw_capability: Any) -> SharedIntegrationCapabilityGrant:
    if not isinstance(raw_capability, dict):
        raise ValueError("shared integration capability grant must be an object")
    available = _boolean_field(raw_capability, "available")
    raw_reason = _optional_string_field(raw_capability, "reasonCode")
    if available != (raw_reason is None):
        raise ValueError("shared integration capability grant must carry a reasonCode exactly when unavailable")
    try:
        reason_code = SharedIntegrationGrantReason(raw_reason) if raw_reason is not None else None
    except ValueError as exc:
        raise ValueError(f"shared integration capability reasonCode {raw_reason!r} is not a known reason") from exc
    return SharedIntegrationCapabilityGrant(
        capability=_required_string_field(raw_capability, "capability"),
        reason_code=reason_code,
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
    "SharedIntegrationGrantReason",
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
    "validate_shared_integration_grant_result",
]
