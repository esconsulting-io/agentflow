"""Provider-neutral dispatch for native integration provisioning."""

from dataclasses import asdict
import hashlib
import json
from typing import Any
from uuid import uuid4

from agentflow_core.database.admin_audit_store import record_audit_event
from agentflow_core.database.connection import tenant_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.native_provisioners import (
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    native_integration_provisioner_registry,
    validate_native_integration_state_result,
)


class NativeIntegrationAuditUnavailable(RuntimeError):
    """No owner call was started because durable install intent could not be written."""


class NativeIntegrationInstallUnconfirmed(RuntimeError):
    """The owner may have committed; inspect current state before another install."""

    def __init__(self, operation_id: str):
        self.operation_id = operation_id
        super().__init__("Installation outcome could not be confirmed; refresh its state before retrying")


async def _audit_install(
    principal: AuthenticatedPrincipal,
    provider_id: str,
    operation_id: str,
    *,
    phase: str,
    outcome: dict[str, Any],
) -> None:
    async with tenant_context(principal.tenant_name):
        await record_audit_event(
            tenant_name=principal.tenant_name,
            actor_user_id=principal.user_id,
            actor_principal_kind=principal.principal_kind,
            action=f"native_integration.install.{phase}",
            resource_type="integration",
            resource_id=provider_id,
            before=None,
            after={"operation_id": operation_id, **outcome},
        )


class NativeIntegrationProvisioningService:
    """Dispatch native integration operations to their registered owner."""

    def __init__(self, registry: NativeIntegrationProvisionerRegistry | None = None) -> None:
        self._registry = registry if registry is not None else native_integration_provisioner_registry

    async def get_state(self, provider_id: str, tenant_id: str) -> NativeIntegrationState:
        provisioner = self._registry.require(provider_id)
        return validate_native_integration_state_result(provider_id, await provisioner.get_state(tenant_id))

    async def install(
        self,
        provider_id: str,
        tenant_id: str,
        *,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> NativeIntegrationInstallResult:
        if audit_principal is None:
            return await self._install_owned(provider_id, tenant_id)
        if audit_principal.tenant_name != tenant_id:
            raise ValueError("Install audit principal does not match the requested tenant")
        self._registry.require(provider_id)
        operation_id = str(uuid4())
        try:
            await _audit_install(
                audit_principal, provider_id, operation_id, phase="intent", outcome={"status": "started"}
            )
        except Exception as exc:
            raise NativeIntegrationAuditUnavailable(
                "Install was not started because its audit record is unavailable"
            ) from exc
        try:
            result = await self._install_owned(provider_id, tenant_id)
        except Exception as exc:
            try:
                await _audit_install(
                    audit_principal,
                    provider_id,
                    operation_id,
                    phase="outcome",
                    outcome={"status": "unconfirmed", "error_type": type(exc).__name__},
                )
            except Exception as audit_exc:
                raise NativeIntegrationInstallUnconfirmed(operation_id) from audit_exc
            raise NativeIntegrationInstallUnconfirmed(operation_id) from exc
        try:
            await _audit_install(
                audit_principal,
                provider_id,
                operation_id,
                phase="outcome",
                outcome={
                    "status": "completed",
                    "state_sha256": hashlib.sha256(
                        json.dumps(asdict(result.state), sort_keys=True).encode()
                    ).hexdigest(),
                    "provisioned_tool_count": len(result.provisioned_tool_names),
                    "provisioned_agent_count": len(result.provisioned_agent_names),
                },
            )
        except Exception as exc:
            raise NativeIntegrationInstallUnconfirmed(operation_id) from exc
        return result

    async def _install_owned(self, provider_id: str, tenant_id: str) -> NativeIntegrationInstallResult:
        provisioner = self._registry.require(provider_id)
        result = await provisioner.install(tenant_id)
        if not isinstance(result, NativeIntegrationInstallResult):
            raise TypeError(
                f"Native integration provisioner {provider_id!r} must return NativeIntegrationInstallResult"
            )
        if result.provider_id != provider_id:
            raise ValueError(
                f"Native integration provisioner {provider_id!r} returned install result for "
                f"provider {result.provider_id!r}"
            )
        validate_native_integration_state_result(provider_id, result.state)
        return result

    async def test_connection(self, provider_id: str, tenant_id: str) -> NativeIntegrationTestResult:
        provisioner = self._registry.require(provider_id)
        result = await provisioner.test_connection(tenant_id)
        if not isinstance(result, NativeIntegrationTestResult):
            raise TypeError(f"Native integration provisioner {provider_id!r} must return NativeIntegrationTestResult")
        return result


_native_integration_provisioning_service = NativeIntegrationProvisioningService()


def get_native_integration_provisioning_service() -> NativeIntegrationProvisioningService:
    return _native_integration_provisioning_service
