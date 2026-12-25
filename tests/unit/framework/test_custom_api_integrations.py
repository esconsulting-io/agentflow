from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.connections.workspace_keys import WorkspaceApiKey
from agentflow_core.integrations import custom_api_connection
from agentflow_core.integrations.custom_api_catalog import CustomApiRuntimeDefinition, get_custom_api_catalog
from agentflow_core.integrations.custom_api_models import (
    build_custom_api_operation_configuration,
    validate_custom_api_auth_header,
    validate_custom_api_base_url,
)
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tools import custom_api_runtime
from agentflow_core.tools.custom_api_runtime import CustomApiTool
from agentflow_core.tools.tool_service import tool_runtime_from_data

INTEGRATION_ID = "18d0447a-8bca-47e7-a687-bdf757b86175"


def _operation_config():
    return build_custom_api_operation_configuration(
        integration_id=INTEGRATION_ID,
        operation_key="get_order",
        method="GET",
        path="/v1/orders/{order_id}",
        parameters=[
            {"name": "order_id", "location": "path", "required": True, "schema": {"type": "string"}},
            {"name": "expand", "location": "query", "required": False, "schema": {"type": "boolean"}},
        ],
        request_body_schema=None,
        request_body_required=False,
    )[0]


def test_custom_api_contract_rejects_unsafe_destinations_headers_and_path_drift():
    with pytest.raises(ValueError, match="must use https"):
        validate_custom_api_base_url("http://api.example.com")
    with pytest.raises(ValueError, match="IP literal"):
        validate_custom_api_base_url("https://8.8.8.8")
    with pytest.raises(ValueError, match="reserved"):
        validate_custom_api_auth_header("Host")
    with pytest.raises(ValueError, match="exactly match"):
        build_custom_api_operation_configuration(
            integration_id=INTEGRATION_ID,
            operation_key="get_order",
            method="GET",
            path="/v1/orders/{order_id}",
            parameters=[],
            request_body_schema=None,
            request_body_required=False,
        )


def test_persisted_custom_api_operation_hydrates_as_remote_tool_without_credentials():
    config = _operation_config()
    runtime = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id="5fdbb3a8-ddb0-4ca1-a4f6-b066f52bb2ed",
            name="api_orders_get_order",
            description="Get an order",
            function_code=None,
            source="custom",
            configuration={
                "custom_api": config,
                "execution_timeout": 30.0,
                "require_approval": True,
                "approval_timeout": None,
                "auth": "service",
                "supports_async": False,
            },
            metadata={"created_via": "custom_api_integration", "version": 2},
            updated_at=datetime(2026, 8, 5),
        )
    )

    assert isinstance(runtime, CustomApiTool)
    assert runtime.source == "custom"
    assert runtime.auth == "service"
    assert runtime.function_code is None
    assert runtime.version == 2
    assert runtime.api_config.input_schema["required"] == ["order_id"]


class _Content:
    def __init__(self, body: bytes):
        self.body = body

    async def iter_chunked(self, _size: int):
        if self.body:
            yield self.body


class _Response:
    def __init__(self, status: int, body: bytes = b""):
        self.status = status
        self.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
        self.content = _Content(body)
        self.charset = "utf-8"

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class _Session:
    def __init__(self, captured: dict, response: _Response, **_kwargs):
        self.captured = captured
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    def request(self, method, url, **kwargs):
        self.captured.update({"method": method, "url": url, **kwargs})
        return self.response


async def test_custom_api_runtime_injects_tenant_key_into_fixed_header_and_hides_it_from_http_errors(monkeypatch):
    captured: dict = {}
    secret = "never-return-this-secret"
    definition = CustomApiRuntimeDefinition(
        id=INTEGRATION_ID,
        display_name="Example API",
        base_url="https://api.example.com/root",
        auth_type="api_key",
        auth_header_name="X-Workspace-Key",
        is_active=True,
    )
    monkeypatch.setattr(
        get_custom_api_catalog(),
        "get_runtime_definition",
        AsyncMock(return_value=definition),
    )
    credential_resolver = AsyncMock(
        return_value=WorkspaceApiKey(
            provider_id=f"custom_api:{INTEGRATION_ID}",
            connection_id="0f1f7c5e-5a1b-4c87-9d6e-0d6a2b8f1a11",
            source="tenant",
            fields={"api_key": secret},
        )
    )
    monkeypatch.setattr(custom_api_connection, "resolve_tenant_workspace_api_key", credential_resolver)
    monkeypatch.setattr(custom_api_runtime, "assert_url_fetch_allowed", AsyncMock())
    monkeypatch.setattr(custom_api_runtime.aiohttp, "TCPConnector", lambda **_kwargs: SimpleNamespace())
    monkeypatch.setattr(
        custom_api_runtime,
        "create_http_session",
        lambda **kwargs: _Session(captured, _Response(401), **kwargs),
    )
    tool = CustomApiTool(
        name="api_orders_get_order",
        description="Get an order",
        api_config=tool_runtime_from_data(
            ToolData(
                is_public=True,
                id="5fdbb3a8-ddb0-4ca1-a4f6-b066f52bb2ed",
                name="api_orders_get_order",
                description="Get an order",
                function_code=None,
                source="custom",
                configuration={
                    "custom_api": _operation_config(),
                    "execution_timeout": 30.0,
                    "require_approval": True,
                    "approval_timeout": None,
                    "auth": "service",
                    "supports_async": False,
                },
            )
        ).api_config,
    )

    with pytest.raises(RuntimeError, match="HTTP 401") as exc_info:
        await tool._call_api({"order_id": "a/b", "expand": True}, tenant_id="tenant-a", timeout=10)

    assert secret not in str(exc_info.value)
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.example.com/root/v1/orders/a%2Fb"
    assert captured["params"] == {"expand": True}
    assert captured["headers"]["X-Workspace-Key"] == secret
    credential_resolver.assert_awaited_once()


async def test_query_key_transport_failure_does_not_leak_through_chained_traceback(monkeypatch):
    import traceback

    import aiohttp

    from agentflow_core.exceptions import ToolExecutionError
    from agentflow_core.integrations.custom_api_models import parse_custom_api_tool_configuration

    tool = CustomApiTool(
        name="api_orders_get_order",
        description="Read orders",
        api_config=parse_custom_api_tool_configuration({"custom_api": _operation_config()}),
    )
    monkeypatch.setattr(
        tool, "_call_api", AsyncMock(side_effect=aiohttp.ClientError("https://example.com?access_key=secret-marker"))
    )
    with pytest.raises(ToolExecutionError) as error:
        await tool._execute_live(
            {},
            SimpleNamespace(call_id="test", cancellation_token=None),
            SimpleNamespace(identity=SimpleNamespace(tenant_id="tenant-a")),
            call_timeout=tool.timeout,
        )
    assert "secret-marker" not in "".join(traceback.format_exception(error.value))
