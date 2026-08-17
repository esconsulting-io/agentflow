"""Typed ownership contract for native integration provisioning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import threading
from typing import Literal, Protocol, runtime_checkable

from framework.integrations.manifests import IntegrationManifest, get_integration_manifest

NativeAvailabilitySource = Literal["managed_secret", "none"]
NativeAvailabilityState = Literal["available", "not_configured"]
NativeProvisioningStateValue = Literal["not_installed", "enabled", "disabled", "partial"]


@dataclass(frozen=True, slots=True)
class NativeIntegrationAvailability:
    configured: bool
    state: NativeAvailabilityState
    source: NativeAvailabilitySource
    message: str | None = None


@dataclass(frozen=True, slots=True)
class NativeToolBindingState:
    tool_name: str
    agent_name: str | None
    capability: str | None
    tool_exists: bool
    tool_enabled: bool
    assignment_exists: bool
    assignment_enabled: bool

    @property
    def installed(self) -> bool:
        return self.tool_exists and (self.agent_name is None or self.assignment_exists)

    @property
    def enabled(self) -> bool:
        return self.tool_enabled and (self.agent_name is None or self.assignment_enabled)


@dataclass(frozen=True, slots=True)
class NativeAgentBindingState:
    agent_name: str
    binding_type: str
    parent_agent_name: str | None
    agent_exists: bool
    relationship_exists: bool
    relationship_enabled: bool

    @property
    def installed(self) -> bool:
        return self.agent_exists and (self.parent_agent_name is None or self.relationship_exists)

    @property
    def enabled(self) -> bool:
        return self.agent_exists and (self.parent_agent_name is None or self.relationship_enabled)


@dataclass(frozen=True, slots=True)
class NativeProvisioningState:
    provider_id: str
    state: NativeProvisioningStateValue
    installed: bool
    enabled: bool
    disabled: bool
    tool_bindings: tuple[NativeToolBindingState, ...]
    agent_bindings: tuple[NativeAgentBindingState, ...]

    @property
    def enabled_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if binding.installed and binding.enabled)

    @property
    def disabled_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if binding.installed and not binding.enabled)

    @property
    def missing_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if not binding.installed)

    @property
    def enabled_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if binding.installed and binding.enabled)

    @property
    def disabled_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if binding.installed and not binding.enabled)

    @property
    def missing_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if not binding.installed)


@dataclass(frozen=True, slots=True)
class NativeIntegrationState:
    provider_id: str
    availability: NativeIntegrationAvailability
    provisioning: NativeProvisioningState


@dataclass(frozen=True, slots=True)
class NativeIntegrationInstallResult:
    provider_id: str
    state: NativeIntegrationState
    provisioned_tool_names: tuple[str, ...]
    provisioned_agent_names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NativeIntegrationTestResult:
    ok: bool
    error: str | None = None


@runtime_checkable
class NativeIntegrationProvisioner(Protocol):
    """Provider-owned behavior for one native integration manifest."""

    async def get_state(self, tenant_id: str) -> NativeIntegrationState: ...

    async def install(self, tenant_id: str) -> NativeIntegrationInstallResult: ...

    async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult: ...


class DuplicateNativeIntegrationProvisionerError(ValueError):
    """Raised when two implementations claim the same integration id."""


class NativeIntegrationProvisionerNotFoundError(ValueError):
    """Raised when a native manifest has no registered provisioner."""


def require_native_integration_manifest(provider_id: str) -> IntegrationManifest:
    """Return an exact managed-key-pair manifest or reject the integration."""
    manifest = get_integration_manifest(provider_id)
    if manifest.credential_mode != "managed_key_pair":
        raise ValueError(f"Integration {provider_id!r} is not a native manifest-backed provider.")
    return manifest


class NativeIntegrationProvisionerRegistry:
    """Deterministic process-wide ownership for native integration behavior."""

    def __init__(self) -> None:
        self._provisioners: dict[str, NativeIntegrationProvisioner] = {}
        self._lock = threading.RLock()

    def register(self, integration_id: str, provisioner: NativeIntegrationProvisioner) -> None:
        manifest = require_native_integration_manifest(integration_id)
        if not isinstance(provisioner, NativeIntegrationProvisioner):
            raise TypeError(
                f"Native integration provisioner for {manifest.provider_id!r} must implement "
                "get_state, install, and test_connection"
            )
        with self._lock:
            existing = self._provisioners.get(manifest.provider_id)
            if existing is provisioner:
                return
            if existing is not None:
                raise DuplicateNativeIntegrationProvisionerError(
                    f"Native integration provisioner for {manifest.provider_id!r} is already registered"
                )
            self._provisioners[manifest.provider_id] = provisioner

    def require(self, integration_id: str) -> NativeIntegrationProvisioner:
        manifest = require_native_integration_manifest(integration_id)
        with self._lock:
            provisioner = self._provisioners.get(manifest.provider_id)
            if provisioner is not None:
                return provisioner
            available = tuple(sorted(self._provisioners))
        available_text = ", ".join(available) if available else "none"
        raise NativeIntegrationProvisionerNotFoundError(
            f"Native integration {manifest.provider_id!r} has no registered provisioner. "
            f"Available native integration provisioners: {available_text}."
        )

    def list_integration_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._provisioners))

    def snapshot(self) -> Mapping[str, NativeIntegrationProvisioner]:
        with self._lock:
            return dict(self._provisioners)

    def restore(self, snapshot: Mapping[str, NativeIntegrationProvisioner]) -> None:
        with self._lock:
            self._provisioners.clear()
            self._provisioners.update(snapshot)


native_integration_provisioner_registry = NativeIntegrationProvisionerRegistry()


def register_native_integration_provisioner(
    integration_id: str,
    provisioner: NativeIntegrationProvisioner,
) -> None:
    """Register the sole provisioner implementation for a native integration."""
    native_integration_provisioner_registry.register(integration_id, provisioner)


def validate_native_integration_state_result(integration_id: str, result: object) -> NativeIntegrationState:
    """Enforce the exact state model and provider ownership at dispatch."""
    if not isinstance(result, NativeIntegrationState):
        raise TypeError(f"Native integration provisioner {integration_id!r} must return NativeIntegrationState")
    provider_ids = (result.provider_id, result.provisioning.provider_id)
    if provider_ids != (integration_id, integration_id):
        raise ValueError(
            f"Native integration provisioner {integration_id!r} returned state for provider ids {provider_ids!r}"
        )
    return result


__all__ = [
    "DuplicateNativeIntegrationProvisionerError",
    "NativeAgentBindingState",
    "NativeIntegrationAvailability",
    "NativeIntegrationInstallResult",
    "NativeIntegrationProvisioner",
    "NativeIntegrationProvisionerNotFoundError",
    "NativeIntegrationProvisionerRegistry",
    "NativeIntegrationState",
    "NativeIntegrationTestResult",
    "NativeProvisioningState",
    "NativeToolBindingState",
    "native_integration_provisioner_registry",
    "register_native_integration_provisioner",
    "require_native_integration_manifest",
    "validate_native_integration_state_result",
]
