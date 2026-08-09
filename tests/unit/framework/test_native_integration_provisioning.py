from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import integrations as integrations_endpoint_module
from framework.extensions import register_native_integration_provisioner
from framework.integrations import native_provisioning as native_provisioning_module
from framework.integrations.native_provisioners import (
    DuplicateNativeIntegrationProvisionerError,
    NativeAgentBindingState,
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerNotFoundError,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    native_integration_provisioner_registry,
    require_native_integration_manifest,
)
from framework.integrations.native_provisioning import (
    NativeIntegrationProvisioningService,
    NativeToolBindingState,
    SnowflakeNativeIntegrationProvisioner,
    _provisioning_state,
    get_native_integration_provisioning_service,
)
from framework.services.snowflake_service import SnowflakeReadOnlyConnectionStatus, SnowflakeTenantClient
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_STATUS_UNCONFIGURED,
    IntegrationStatus,
)


def _tool_state(
    *,
    tool_exists: bool = True,
    tool_enabled: bool = True,
    assignment_exists: bool = True,
    assignment_enabled: bool = True,
) -> NativeToolBindingState:
    return NativeToolBindingState(
        tool_name="list_schemas",
        agent_name="SnowflakeAgent",
        capability="schema_discovery",
        tool_exists=tool_exists,
        tool_enabled=tool_enabled,
        assignment_exists=assignment_exists,
        assignment_enabled=assignment_enabled,
    )


def _agent_state(
    *,
    agent_exists: bool = True,
    relationship_exists: bool = True,
    relationship_enabled: bool = True,
) -> NativeAgentBindingState:
    return NativeAgentBindingState(
        agent_name="SnowflakeAgent",
        binding_type="sub_agent",
        parent_agent_name="MainAgent",
        agent_exists=agent_exists,
        relationship_exists=relationship_exists,
        relationship_enabled=relationship_enabled,
    )


def _integration_status(integration_id: str) -> IntegrationStatus:
    return IntegrationStatus(
        integration_id=integration_id,
        display_name=integration_id.title(),
        category="test",
        description="Test integration",
        status=INTEGRATION_STATUS_UNCONFIGURED,
        is_active=False,
        last_tested_at=None,
        last_test_error=None,
        fields=(),
    )


def _native_state() -> NativeIntegrationState:
    return NativeIntegrationState(
        provider_id="snowflake",
        availability=NativeIntegrationAvailability(
            configured=True,
            state="available",
            source="managed_secret",
            message=None,
        ),
        provisioning=_provisioning_state("snowflake", (_tool_state(),), (_agent_state(),)),
    )


def test_require_native_manifest_accepts_snowflake_and_rejects_external_key_provider() -> None:
    manifest = require_native_integration_manifest("snowflake")

    assert manifest.provider_id == "snowflake"
    assert manifest.credential_mode == "managed_key_pair"

    with pytest.raises(ValueError, match="not a native manifest-backed provider"):
        require_native_integration_manifest("perplexity")
    with pytest.raises(ValueError, match="not a native manifest-backed provider"):
        require_native_integration_manifest("slack_agent")


def test_native_provisioner_registry_rejects_duplicate_ownership_and_reports_absent_provider() -> None:
    registry = NativeIntegrationProvisionerRegistry()
    first = SnowflakeNativeIntegrationProvisioner()
    registry.register("snowflake", first)
    registry.register("snowflake", first)

    with pytest.raises(DuplicateNativeIntegrationProvisionerError, match="snowflake.*already registered"):
        registry.register("snowflake", SnowflakeNativeIntegrationProvisioner())

    empty_registry = NativeIntegrationProvisionerRegistry()
    with pytest.raises(NativeIntegrationProvisionerNotFoundError, match="snowflake.*no registered provisioner.*none"):
        empty_registry.require("snowflake")

    with pytest.raises(ValueError, match="Unknown integration provider id 'unknown'"):
        registry.require("unknown")


@pytest.mark.asyncio
async def test_native_provisioning_service_dispatches_each_operation_once_without_additional_io() -> None:
    state = _native_state()
    install_result = NativeIntegrationInstallResult(
        provider_id="snowflake",
        state=state,
        provisioned_tool_names=("list_schemas",),
        provisioned_agent_names=("SnowflakeAgent",),
    )
    calls: list[tuple[str, str]] = []

    class FakeProvisioner:
        async def get_state(self, tenant_id: str) -> NativeIntegrationState:
            calls.append(("get_state", tenant_id))
            return state

        async def install(self, tenant_id: str) -> NativeIntegrationInstallResult:
            calls.append(("install", tenant_id))
            return install_result

        async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult:
            calls.append(("test_connection", tenant_id))
            return NativeIntegrationTestResult(ok=True)

    snapshot = native_integration_provisioner_registry.snapshot()
    native_integration_provisioner_registry.restore({})
    try:
        register_native_integration_provisioner("snowflake", FakeProvisioner())
        service = get_native_integration_provisioning_service()

        assert await service.get_state("snowflake", "tenant-a") is state
        assert await service.install("snowflake", "tenant-a") is install_result
        assert await service.test_connection("snowflake", "tenant-a") == NativeIntegrationTestResult(ok=True)
        assert calls == [
            ("get_state", "tenant-a"),
            ("install", "tenant-a"),
            ("test_connection", "tenant-a"),
        ]
    finally:
        native_integration_provisioner_registry.restore(snapshot)


@pytest.mark.asyncio
async def test_native_provisioning_service_rejects_non_contract_result() -> None:
    class InvalidProvisioner:
        async def get_state(self, tenant_id: str) -> dict[str, str]:
            return {"tenant_id": tenant_id}

        async def install(self, tenant_id: str) -> NativeIntegrationInstallResult:
            raise AssertionError(tenant_id)

        async def test_connection(self, tenant_id: str) -> NativeIntegrationTestResult:
            raise AssertionError(tenant_id)

    registry = NativeIntegrationProvisionerRegistry()
    registry.register("snowflake", InvalidProvisioner())

    with pytest.raises(TypeError, match="must return NativeIntegrationState"):
        await NativeIntegrationProvisioningService(registry).get_state("snowflake", "tenant-a")


def test_provisioning_state_reports_enabled_when_every_binding_is_enabled() -> None:
    state = _provisioning_state("snowflake", (_tool_state(),), (_agent_state(),))

    assert state.state == "enabled"
    assert state.installed is True
    assert state.enabled is True
    assert state.disabled is False
    assert state.enabled_tool_names == ("list_schemas",)
    assert state.enabled_agent_names == ("SnowflakeAgent",)
    assert state.missing_tool_names == ()


def test_provisioning_state_preserves_admin_disabled_assignments() -> None:
    state = _provisioning_state(
        "snowflake",
        (_tool_state(assignment_enabled=False),),
        (_agent_state(relationship_enabled=False),),
    )

    assert state.state == "disabled"
    assert state.installed is True
    assert state.enabled is False
    assert state.disabled is True
    assert state.disabled_tool_names == ("list_schemas",)
    assert state.disabled_agent_names == ("SnowflakeAgent",)


def test_provisioning_state_reports_partial_when_some_bindings_are_missing() -> None:
    state = _provisioning_state(
        "snowflake",
        (
            _tool_state(),
            NativeToolBindingState(
                tool_name="execute_sql",
                agent_name="SnowflakeAgent",
                capability="read_only_sql_execution",
                tool_exists=False,
                tool_enabled=False,
                assignment_exists=False,
                assignment_enabled=False,
            ),
        ),
        (_agent_state(),),
    )

    assert state.state == "partial"
    assert state.installed is False
    assert state.missing_tool_names == ("execute_sql",)


@pytest.mark.asyncio
async def test_native_connection_test_delegates_to_snowflake_tenant_client(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    class FakeSnowflakeTenantClient:
        async def check_read_only_secret(self, tenant: str) -> SnowflakeReadOnlyConnectionStatus:
            pytest.fail(f"test_connection should not preflight Snowflake availability for {tenant!r}")

        async def test_read_only_connection(self, tenant: str) -> SnowflakeReadOnlyConnectionStatus:
            assert tenant == "tenant-a"
            calls.append(("test_read_only_connection", tenant))
            return SnowflakeReadOnlyConnectionStatus(configured=True)

    monkeypatch.setattr(SnowflakeTenantClient, "get_instance", lambda: FakeSnowflakeTenantClient())

    result = await get_native_integration_provisioning_service().test_connection("snowflake", "tenant-a")

    assert result == NativeIntegrationTestResult(ok=True, error=None)
    assert calls == [("test_read_only_connection", "tenant-a")]


@pytest.mark.asyncio
async def test_native_connection_test_returns_safe_error_when_client_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "plaintext-secret"

    class FakeSnowflakeTenantClient:
        async def test_read_only_connection(self, tenant: str) -> SnowflakeReadOnlyConnectionStatus:
            assert tenant == "tenant-a"
            raise RuntimeError(f"failed api_key={secret}")

    monkeypatch.setattr(SnowflakeTenantClient, "get_instance", lambda: FakeSnowflakeTenantClient())

    result = await get_native_integration_provisioning_service().test_connection("snowflake", "tenant-a")

    assert result.ok is False
    assert result.error is not None
    assert secret not in result.error
    assert "api_key=[REDACTED]" in result.error


@pytest.mark.asyncio
async def test_native_states_for_statuses_fetches_only_native_integrations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    snowflake_state = _native_state()

    async def safe_native_state(integration_id: str, tenant_id: str) -> NativeIntegrationState:
        calls.append((integration_id, tenant_id))
        return snowflake_state

    monkeypatch.setattr(integrations_endpoint_module, "_safe_native_state", safe_native_state)

    states = await integrations_endpoint_module._native_states_for_statuses(
        [_integration_status("perplexity"), _integration_status("snowflake"), _integration_status("slack_agent")],
        "tenant-a",
    )

    assert states == {"snowflake": snowflake_state}
    assert calls == [("snowflake", "tenant-a")]


@pytest.mark.asyncio
async def test_safe_native_state_returns_none_when_status_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeNativeIntegrationProvisioningService:
        async def get_state(self, provider_id: str, tenant_id: str) -> NativeIntegrationState:
            assert provider_id == "snowflake"
            assert tenant_id == "tenant-a"
            raise RuntimeError("failed secret=plaintext")

    monkeypatch.setattr(
        integrations_endpoint_module,
        "get_native_integration_provisioning_service",
        lambda: FakeNativeIntegrationProvisioningService(),
    )

    state = await integrations_endpoint_module._safe_native_state("snowflake", "tenant-a")

    assert state is None


@pytest.mark.asyncio
async def test_insert_missing_tool_assignments_batches_manifest_bindings() -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.calls: list[tuple[object, dict[str, str]]] = []

        async def execute(self, statement, params: dict[str, str]):  # noqa: ANN001 - mirrors SQLAlchemy session
            self.calls.append((statement, params))
            return [SimpleNamespace(tool_name="list_schemas"), SimpleNamespace(tool_name="execute_sql")]

    session = FakeSession()
    service = SnowflakeNativeIntegrationProvisioner()
    manifest = require_native_integration_manifest("snowflake")

    provisioned = await service._insert_missing_tool_assignments(session, manifest)

    assert provisioned == ["list_schemas", "execute_sql"]
    assert len(session.calls) == 1
    statement, params = session.calls[0]
    sql = str(statement)
    assert "WITH requested(tool_name, agent_name) AS" in sql
    assert "RETURNING agent_tools.tool_id" in sql
    assert "JOIN tools ON tools.id = inserted.tool_id" in sql
    assert params["tool_name_0"] == "list_schemas"
    assert params["agent_name_0"] == "SnowflakeAgent"
    assert params["tool_name_4"] == "execute_sql"
    assert params["agent_name_4"] == "SnowflakeAgent"


@pytest.mark.asyncio
async def test_install_rolls_back_manifest_binding_transaction_on_relationship_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeTransaction:
        committed = False
        rolled_back = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001 - async context protocol
            if exc_type is None:
                self.committed = True
            else:
                self.rolled_back = True

    class FakeSession:
        def __init__(self) -> None:
            self.transaction = FakeTransaction()

        async def execute(self, _statement, _params):
            return SimpleNamespace(fetchall=lambda: [])

        def begin(self) -> FakeTransaction:
            return self.transaction

    class FakeSessionContext:
        def __init__(self, session: FakeSession) -> None:
            self.session = session

        async def __aenter__(self) -> FakeSession:
            return self.session

        async def __aexit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001 - async context protocol
            return None

    class FakeDatabase:
        def __init__(self, session: FakeSession) -> None:
            self.session = session

        def async_session_factory(self) -> FakeSessionContext:
            return FakeSessionContext(self.session)

    service = SnowflakeNativeIntegrationProvisioner()
    session = FakeSession()
    calls: list[str] = []

    async def insert_tools(fake_session: FakeSession, manifest) -> list[str]:  # noqa: ANN001 - mirrors helper shape
        assert fake_session is session
        assert manifest.provider_id == "snowflake"
        calls.append("tools")
        return ["list_schemas"]

    async def insert_relationships(fake_session: FakeSession, manifest) -> list[str]:  # noqa: ANN001 - mirrors helper shape
        assert fake_session is session
        assert manifest.provider_id == "snowflake"
        calls.append("relationships")
        raise RuntimeError("relationship insert failed")

    monkeypatch.setattr(native_provisioning_module, "get_database", AsyncMock(return_value=FakeDatabase(session)))
    monkeypatch.setattr(service, "_insert_missing_tool_assignments", insert_tools)
    monkeypatch.setattr(service, "_insert_missing_agent_relationships", insert_relationships)

    with pytest.raises(RuntimeError, match="relationship insert failed"):
        await service.install("tenant-a")

    assert calls == ["tools", "relationships"]
    assert session.transaction.rolled_back is True
    assert session.transaction.committed is False
