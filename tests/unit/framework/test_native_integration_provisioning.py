from __future__ import annotations

import pytest

from framework.integrations import manifests as manifests_module
from framework.integrations.manifests import IntegrationManifest
from framework.integrations.native_provisioners import (
    DuplicateNativeIntegrationProvisionerError,
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerNotFoundError,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    NativeProvisioningState,
)
from framework.integrations.native_provisioning import NativeIntegrationProvisioningService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def register_test_native_manifest():
    snapshot = dict(manifests_module.INTEGRATION_MANIFESTS)
    manifests_module.INTEGRATION_MANIFESTS["test_native"] = IntegrationManifest(
        provider_id="test_native",
        display_name="Test native",
        category="test",
        description="Test-only native integration.",
        auth_scheme="key_pair",
        credential_mode="managed_key_pair",
        fields=(),
        docs_url="https://example.com/docs",
        probe=None,
        capabilities=("test",),
    )
    try:
        yield
    finally:
        manifests_module.INTEGRATION_MANIFESTS.clear()
        manifests_module.INTEGRATION_MANIFESTS.update(snapshot)


def _state() -> NativeIntegrationState:
    return NativeIntegrationState(
        provider_id="test_native",
        availability=NativeIntegrationAvailability(configured=True, state="available", source="managed_secret"),
        provisioning=NativeProvisioningState(
            provider_id="test_native",
            state="enabled",
            installed=True,
            enabled=True,
            disabled=False,
            tool_bindings=(),
            agent_bindings=(),
        ),
    )


def test_native_provisioner_registry_rejects_duplicate_ownership_and_reports_absence() -> None:
    class Provisioner:
        async def get_state(self, tenant_id: str) -> NativeIntegrationState:
            raise AssertionError(tenant_id)

        async def install(self, tenant_id: str) -> NativeIntegrationInstallResult:
            raise AssertionError(tenant_id)

        async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult:
            raise AssertionError(tenant_id)

    registry = NativeIntegrationProvisionerRegistry()
    first = Provisioner()
    registry.register("test_native", first)
    registry.register("test_native", first)

    with pytest.raises(DuplicateNativeIntegrationProvisionerError, match="test_native.*already registered"):
        registry.register("test_native", Provisioner())
    with pytest.raises(NativeIntegrationProvisionerNotFoundError, match="no registered provisioner"):
        NativeIntegrationProvisionerRegistry().require("test_native")


@pytest.mark.asyncio
async def test_native_provisioning_service_dispatches_each_operation_once() -> None:
    state = _state()
    install_result = NativeIntegrationInstallResult(
        provider_id="test_native",
        state=state,
        provisioned_tool_names=(),
        provisioned_agent_names=(),
    )
    calls: list[tuple[str, str]] = []

    class Provisioner:
        async def get_state(self, tenant_id: str) -> NativeIntegrationState:
            calls.append(("get_state", tenant_id))
            return state

        async def install(self, tenant_id: str) -> NativeIntegrationInstallResult:
            calls.append(("install", tenant_id))
            return install_result

        async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult:
            calls.append(("test_connection", tenant_id))
            return NativeIntegrationTestResult(ok=True)

    registry = NativeIntegrationProvisionerRegistry()
    registry.register("test_native", Provisioner())
    service = NativeIntegrationProvisioningService(registry)

    assert await service.get_state("test_native", "tenant-a") is state
    assert await service.install("test_native", "tenant-a") is install_result
    assert await service.test_connection("test_native", "tenant-a") == NativeIntegrationTestResult(ok=True)
    assert calls == [
        ("get_state", "tenant-a"),
        ("install", "tenant-a"),
        ("test_connection", "tenant-a"),
    ]


@pytest.mark.asyncio
async def test_native_provisioning_service_rejects_non_contract_results() -> None:
    class InvalidProvisioner:
        async def get_state(self, tenant_id: str) -> dict[str, str]:
            return {"tenant_id": tenant_id}

        async def install(self, tenant_id: str) -> NativeIntegrationInstallResult:
            raise AssertionError(tenant_id)

        async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult:
            raise AssertionError(tenant_id)

    registry = NativeIntegrationProvisionerRegistry()
    registry.register("test_native", InvalidProvisioner())

    with pytest.raises(TypeError, match="must return NativeIntegrationState"):
        await NativeIntegrationProvisioningService(registry).get_state("test_native", "tenant-a")
