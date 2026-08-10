"""Provider-neutral dispatch for native integration provisioning."""

from framework.integrations.native_provisioners import (
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    native_integration_provisioner_registry,
    validate_native_integration_state_result,
)


class NativeIntegrationProvisioningService:
    """Dispatch native integration operations to their registered owner."""

    def __init__(self, registry: NativeIntegrationProvisionerRegistry | None = None) -> None:
        self._registry = registry if registry is not None else native_integration_provisioner_registry

    async def get_state(self, provider_id: str, tenant_id: str) -> NativeIntegrationState:
        provisioner = self._registry.require(provider_id)
        return validate_native_integration_state_result(provider_id, await provisioner.get_state(tenant_id))

    async def install(self, provider_id: str, tenant_id: str) -> NativeIntegrationInstallResult:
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
