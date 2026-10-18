from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.integrations.availability import IntegrationAvailability
from framework.integrations.tool_dependencies import (
    IntegrationDependencyMode,
    IntegrationToolDependency,
    clear_customer_tool_integration_dependencies,
    get_required_integration_ids_for_tool,
    register_customer_tool_integration_dependencies,
)
from framework.tools.sandbox.host_bridge import (
    SandboxHostBridge,
    SandboxHostContext,
    integration_dependencies_from_configuration,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_customer_tool_dependencies() -> None:
    clear_customer_tool_integration_dependencies()


async def test_host_bridge_rejects_missing_tenant_context() -> None:
    bridge = SandboxHostBridge(
        SandboxHostContext(tool_name="customer_quote", tenant_id=""),
        integration_dependencies=(
            IntegrationToolDependency(
                integration_id="alpaca",
                tool_name="customer_quote",
                mode=IntegrationDependencyMode.REQUIRED,
            ),
        ),
    )

    with pytest.raises(ToolError, match="Tenant context is required"):
        await bridge.handle_async("integration.credential", {"integration_id": "alpaca"})


async def test_from_tool_configuration_rejects_missing_tenant_id() -> None:
    with pytest.raises(ToolError, match="Tenant context is required"):
        SandboxHostBridge.from_tool_configuration(
            "customer_quote",
            {"integration_dependencies": [{"integration_id": "alpaca", "mode": "required"}]},
            tenant_id="",
        )


async def test_host_bridge_rejects_undeclared_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = SandboxHostBridge(
        SandboxHostContext(tool_name="customer_quote", tenant_id="tenant-1"),
        integration_dependencies=(
            IntegrationToolDependency(
                integration_id="perplexity",
                tool_name="customer_quote",
                mode=IntegrationDependencyMode.REQUIRED,
            ),
        ),
    )

    with pytest.raises(ToolError, match="has not declared integration dependency 'alpaca'"):
        await bridge.handle_async("integration.credential", {"integration_id": "alpaca"})


async def test_host_bridge_does_not_inherit_static_registry_without_config_deps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox tool must not inherit first-party integration deps by tool-name collision."""
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.get_integration_availability",
        AsyncMock(
            return_value=IntegrationAvailability(
                integration_id="perplexity",
                configured=True,
                source="tenant",
                status="configured",
            )
        ),
    )
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.resolve_integration_credentials",
        AsyncMock(return_value={"api_key": "secret"}),
    )

    bridge = SandboxHostBridge.from_tool_configuration(
        "search_web",
        {"integration_dependencies": []},
        tenant_id="tenant-1",
    )

    with pytest.raises(ToolError, match="has not declared integration dependency 'perplexity'"):
        await bridge.handle_async("integration.credential", {"integration_id": "perplexity"})


def test_integration_dependencies_from_configuration_parses_persisted_entries() -> None:
    dependencies = integration_dependencies_from_configuration(
        "customer_quote",
        {
            "integration_dependencies": [
                {"integration_id": "alpaca", "mode": "required"},
                {"integration_id": "perplexity", "mode": "optional"},
            ]
        },
    )

    assert [dependency.integration_id for dependency in dependencies] == ["alpaca", "perplexity"]


async def test_from_tool_configuration_allows_only_declared_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.get_integration_availability",
        AsyncMock(
            return_value=IntegrationAvailability(
                integration_id="alpaca",
                configured=True,
                source="tenant",
                status="configured",
            )
        ),
    )
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.resolve_integration_credentials",
        AsyncMock(return_value={"api_key_id": "key-id", "secret_key": "secret"}),
    )

    bridge = SandboxHostBridge.from_tool_configuration(
        "customer_quote",
        {"integration_dependencies": [{"integration_id": "alpaca", "mode": "required"}]},
        tenant_id="tenant-1",
    )

    credentials = await bridge.handle_async("integration.credential", {"integration_id": "alpaca"})
    assert credentials == {"api_key_id": "key-id", "secret_key": "secret"}

    with pytest.raises(ToolError, match="has not declared integration dependency 'perplexity'"):
        await bridge.handle_async("integration.credential", {"integration_id": "perplexity"})


async def test_host_bridge_returns_declared_integration_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.get_integration_availability",
        AsyncMock(
            return_value=IntegrationAvailability(
                integration_id="alpaca",
                configured=True,
                source="tenant",
                status="configured",
            )
        ),
    )
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.resolve_integration_credentials",
        AsyncMock(return_value={"api_key_id": "key-id", "secret_key": "secret"}),
    )

    bridge = SandboxHostBridge(
        SandboxHostContext(tool_name="customer_quote", tenant_id="tenant-1"),
        integration_dependencies=(
            IntegrationToolDependency(
                integration_id="alpaca",
                tool_name="customer_quote",
                mode=IntegrationDependencyMode.REQUIRED,
            ),
        ),
    )

    credentials = await bridge.handle_async("integration.credential", {"integration_id": "alpaca"})
    assert credentials == {"api_key_id": "key-id", "secret_key": "secret"}


async def test_host_bridge_handle_dispatches_to_running_event_loop_from_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sandbox worker threads must not call asyncio.run() against loop-bound DB pools."""
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.get_integration_availability",
        AsyncMock(
            return_value=IntegrationAvailability(
                integration_id="alpaca",
                configured=True,
                source="tenant",
                status="configured",
            )
        ),
    )
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.resolve_integration_credentials",
        AsyncMock(return_value={"api_key_id": "key-id", "secret_key": "secret"}),
    )

    loop = asyncio.get_running_loop()
    bridge = SandboxHostBridge.from_tool_configuration(
        "customer_quote",
        {"integration_dependencies": [{"integration_id": "alpaca", "mode": "required"}]},
        tenant_id="tenant-1",
        event_loop=loop,
    )

    credentials = await asyncio.to_thread(
        bridge.handle,
        "integration.credential",
        {"integration_id": "alpaca"},
    )
    assert credentials == {"api_key_id": "key-id", "secret_key": "secret"}


def test_customer_tool_required_integration_ids_include_db_backed_dependencies() -> None:
    register_customer_tool_integration_dependencies(
        "customer_quote",
        [{"integration_id": "alpaca", "mode": "required"}],
    )

    assert get_required_integration_ids_for_tool("customer_quote") == ("alpaca",)


@pytest.mark.parametrize("reference", ["3612cdfe-9e6c-4396-97ef-499012fc1974", "customer_api"])
async def test_declared_custom_api_resolves_only_its_tenant_credentials(
    monkeypatch: pytest.MonkeyPatch, reference
) -> None:
    from types import SimpleNamespace

    integration_id = "3612cdfe-9e6c-4396-97ef-499012fc1974"
    service = SimpleNamespace(
        get_runtime_definition=AsyncMock(
            return_value=SimpleNamespace(
                id=integration_id,
                auth_query_param=None,
                is_active=True,
                auth_type="api_key",
                base_url="https://api.example.com",
                auth_header_name="X-API-Key",
            )
        )
    )
    keys = SimpleNamespace(resolve_stored_credential=AsyncMock(return_value="private-test-key"))
    monkeypatch.setattr("framework.integrations.custom_api_service.get_custom_api_integration_service", lambda: service)
    monkeypatch.setattr(
        "framework.integrations.custom_api_connection.get_tenant_external_api_key_service", lambda: keys
    )
    bridge = SandboxHostBridge.from_tool_configuration(
        "call_api",
        {
            "integration_dependencies": [{"integration_id": reference, "mode": "required"}],
        },
        tenant_id="tenant-1",
    )
    result = await bridge.handle_async("integration.credential", {"integration_id": reference})
    assert result == {
        "auth_type": "api_key",
        "base_url": "https://api.example.com",
        "auth_header_name": "X-API-Key",
        "api_key": "private-test-key",
    }
    service.get_runtime_definition.assert_awaited_once_with("tenant-1", reference)
    keys.resolve_stored_credential.assert_awaited_once_with(
        tenant_id="tenant-1",
        integration_id=f"custom_api:{integration_id}",
        field_id="api_key",
    )


@pytest.mark.parametrize("reference", ["3612cdfe-9e6c-4396-97ef-499012fc1974", "customer_api"])
@pytest.mark.parametrize("auth_type", ["api_key", "none"])
async def test_custom_api_bridge_enforces_canonical_scope_before_credentials(
    monkeypatch: pytest.MonkeyPatch, reference: str, auth_type: str
) -> None:
    from types import SimpleNamespace

    from framework.context.tool_context import get_auth_principal, set_auth_principal

    integration_id = "3612cdfe-9e6c-4396-97ef-499012fc1974"
    service = SimpleNamespace(
        get_runtime_definition=AsyncMock(
            return_value=SimpleNamespace(
                id=integration_id,
                is_active=True,
                auth_type=auth_type,
                auth_header_name="X-API-Key",
                auth_query_param=None,
                base_url="https://api.example.com",
            )
        )
    )
    keys = SimpleNamespace(resolve_stored_credential=AsyncMock(return_value="private-test-key"))
    monkeypatch.setattr("framework.integrations.custom_api_service.get_custom_api_integration_service", lambda: service)
    monkeypatch.setattr(
        "framework.integrations.custom_api_connection.get_tenant_external_api_key_service", lambda: keys
    )
    bridge = SandboxHostBridge.from_tool_configuration(
        "call_api",
        {"integration_dependencies": [{"integration_id": reference, "mode": "required"}]},
        tenant_id="tenant-1",
    )
    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": "integration",
                        "resource_id": integration_id,
                        "strategy": "enablement",
                        "binding_action": "remove",
                        "enabled": False,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )
    previous = get_auth_principal()
    set_auth_principal(principal)
    try:
        with pytest.raises(ToolError) as raised:
            await bridge.handle_async("integration.credential", {"integration_id": reference})
        assert raised.value.error_type == "INTEGRATION_SCOPE_DISABLED"
        keys.resolve_stored_credential.assert_not_awaited()
        service.get_runtime_definition.assert_awaited_once_with("tenant-1", reference)

        # The same tenant integration remains usable when the signed decision allows it.
        decision = principal.runtime_context["effectiveConfigDetail"]["resourceDecisions"][0]
        decision.update(enabled=True, binding_action="add")
        result = await bridge.handle_async("integration.credential", {"integration_id": reference})
        assert result["base_url"] == "https://api.example.com"
        if auth_type == "none":
            keys.resolve_stored_credential.assert_not_awaited()
        else:
            keys.resolve_stored_credential.assert_awaited_once()
    finally:
        set_auth_principal(previous)


@pytest.mark.parametrize("declared,active", [(False, True), (True, False), (True, None)])
async def test_custom_api_bridge_fails_before_secret_lookup(monkeypatch: pytest.MonkeyPatch, declared, active) -> None:
    from types import SimpleNamespace

    integration_id = "3612cdfe-9e6c-4396-97ef-499012fc1974"
    definition = None if active is None else SimpleNamespace(is_active=active)
    service = SimpleNamespace(get_runtime_definition=AsyncMock(return_value=definition))
    keys = SimpleNamespace(resolve_stored_credential=AsyncMock())
    monkeypatch.setattr("framework.integrations.custom_api_service.get_custom_api_integration_service", lambda: service)
    monkeypatch.setattr(
        "framework.integrations.custom_api_connection.get_tenant_external_api_key_service", lambda: keys
    )
    bridge = SandboxHostBridge.from_tool_configuration(
        "call_api",
        {
            "integration_dependencies": [{"integration_id": integration_id, "mode": "required"}] if declared else [],
        },
        tenant_id="other-tenant",
    )
    with pytest.raises(ToolError):
        await bridge.handle_async("integration.credential", {"integration_id": integration_id})
    keys.resolve_stored_credential.assert_not_called()
    if not declared:
        service.get_runtime_definition.assert_not_called()
