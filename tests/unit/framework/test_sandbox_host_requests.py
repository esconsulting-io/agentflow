"""Host-mediated HTTP keeps saved authentication and public-network policy outside customer code."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from agentflow_core.config.settings import settings
from agentflow_core.exceptions import ToolError
from agentflow_core.tools.sandbox.host_bridge import SandboxHostBridge
from agentflow_core.tools.sandbox.http_requests import sandbox_http_request


def _bridge():
    return SandboxHostBridge.from_tool_configuration(
        "read_customer",
        {
            "network_allowlist": ["api.example.com"],
            "integration_dependencies": [{"integration_id": "qa_custom_api", "mode": "required"}],
        },
        tenant_id="tenant-a",
    )


@pytest.mark.parametrize("auth_type", ["bearer", "api_key", "api_key_query", "none"])
async def test_integration_client_injects_saved_auth_on_host_and_redacts_response(monkeypatch, auth_type):
    service = SimpleNamespace(
        get_runtime_definition=AsyncMock(
            return_value=SimpleNamespace(
                is_active=True,
                id="00000000-0000-4000-8000-000000000001",
                base_url="https://api.example.com/v1",
                auth_type=auth_type,
                auth_header_name="X-API-Key",
                auth_query_param="key",
            )
        )
    )
    monkeypatch.setattr("agentflow_core.integrations.custom_api_catalog.get_custom_api_catalog", lambda: service)
    monkeypatch.setattr(
        "agentflow_core.integrations.custom_api_connection.resolve_custom_api_key",
        AsyncMock(return_value="synthetic-key"),
    )
    http = AsyncMock(
        return_value={
            "status": 200,
            "headers": {},
            "body_base64": base64.b64encode(b'{"name":"Customer", "echo":"synthetic-key", "rows": [1,2,3]}').decode(),
        }
    )
    monkeypatch.setattr("agentflow_core.tools.sandbox.http_requests.sandbox_http_request", http)
    bridge = _bridge()
    result = await bridge.handle_async(
        "integration.request",
        {"integration_id": "qa_custom_api", "path": "/customers?limit=3", "options": {"method": "GET"}},
    )
    service.get_runtime_definition.assert_awaited_once_with("tenant-a", "qa_custom_api")
    url = http.await_args.args[0]
    args = http.await_args.kwargs
    assert urlsplit(url).hostname == "api.example.com"
    assert urlsplit(url).path == "/v1/customers"
    assert args["allowed_hosts"] == ("api.example.com",)
    assert args["headers"].get("Authorization") == ("Bearer synthetic-key" if auth_type == "bearer" else None)
    assert args["headers"].get("X-API-Key") == ("synthetic-key" if auth_type == "api_key" else None)
    assert parse_qs(urlsplit(url).query).get("key") == (["synthetic-key"] if auth_type == "api_key_query" else None)
    assert result == {"status": 200, "data": {"name": "Customer", "echo": "[REDACTED]", "rows": [1, 2, 3]}}


async def test_raw_credential_retirement_gate_preserves_client_requests_but_refuses_raw_export(monkeypatch):
    monkeypatch.setattr(settings, "SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED", False)
    bridge = _bridge()
    credentials = AsyncMock()
    monkeypatch.setattr(bridge, "_integration_credential", credentials)
    with pytest.raises(ToolError) as error:
        await bridge.handle_async("integration.credential", {"integration_id": "qa_custom_api"})
    assert error.value.error_type == "INTEGRATION_RAW_CREDENTIALS_RETIRED"
    credentials.assert_not_awaited()


async def test_undeclared_integration_cannot_resolve_credentials(monkeypatch):
    bridge = _bridge()
    credentials = AsyncMock()
    monkeypatch.setattr(bridge, "_custom_api_credentials", credentials)
    with pytest.raises(ToolError) as error:
        await bridge.handle_async("integration.request", {"integration_id": "other_api", "path": "/customers"})
    assert error.value.error_type == "INTEGRATION_NOT_DECLARED"
    credentials.assert_not_awaited()


async def test_http_host_refuses_destinations_outside_saved_network_permission(monkeypatch):
    validate = AsyncMock()
    monkeypatch.setattr("agentflow_core.tools.sandbox.http_requests.assert_url_fetch_allowed", validate)
    with pytest.raises(ValueError, match=r"allowlisted HTTP\(S\) destination"):
        await sandbox_http_request(
            "https://other.example.com/customers",
            method="GET",
            headers={},
            body=None,
            allowed_hosts=("api.example.com",),
        )
    validate.assert_not_awaited()
