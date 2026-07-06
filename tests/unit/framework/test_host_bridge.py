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
