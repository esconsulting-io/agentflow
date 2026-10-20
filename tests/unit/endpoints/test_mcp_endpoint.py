from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
from mcp.types import Tool as SdkTool
import pytest
from sqlalchemy.exc import IntegrityError

from app.asgi import app
from app.endpoints import mcp as mcp_endpoint_module
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.mcp import client as mcp_client_module
from framework.mcp.client import DiscoveredMcpTool, McpClientError, McpDiscoveryResult
from framework.mcp.credentials import McpCredentialRecord, McpCredentialSummaryRecord
from framework.mcp.models import McpServerRecord
from framework.mcp.oauth_flow import McpOauthFlowError
from framework.mcp.service import McpService, McpServiceError
from framework.mcp.token_refresh import McpReauthRequiredError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


async def test_discovery_reports_every_invalid_tool_before_catalog_or_provisioning_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(auth_type="none", allowed_credential_scopes=("tenant",))
    sdk_session = AsyncMock()
    sdk_session.__aenter__.return_value = sdk_session
    sdk_session.initialize.return_value = SimpleNamespace(
        serverInfo=SimpleNamespace(name="validation-server", version="1.0"), protocolVersion="2025-11-25"
    )
    sdk_session.list_tools.return_value = SimpleNamespace(
        tools=[
            SdkTool(name="valid", inputSchema={"type": "object"}),
            SdkTool(name="bad_input", inputSchema={"type": "array"}),
            SdkTool(name="bad_output", inputSchema={"type": "object"}, outputSchema={"type": "invalid"}),
        ]
    )

    @asynccontextmanager
    async def _transport(*_args: Any, **_kwargs: Any):
        yield None, None, None

    persist = AsyncMock(side_effect=AssertionError("invalid catalog must not be saved"))
    provision = AsyncMock(side_effect=AssertionError("invalid catalog must not be imported or assigned"))
    monkeypatch.setattr(mcp_client_module, "streamable_http_client", _transport)
    monkeypatch.setattr(mcp_client_module, "ClientSession", lambda *_args: sdk_session)
    monkeypatch.setattr(mcp_client_module, "assert_url_fetch_allowed", AsyncMock(return_value=server.endpoint_url))
    monkeypatch.setattr(McpService, "get_server", AsyncMock(return_value=server))
    monkeypatch.setattr(McpService, "update_server_catalog", persist)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", provision)
    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "bad_input" in detail and "inputSchema.type must be 'object'" in detail
    assert "bad_output" in detail and "outputSchema is not a valid JSON schema" in detail
    persist.assert_not_awaited()
    provision.assert_not_awaited()


def _principal(
    *,
    principal_type: str = "machine",
    scopes: list[str] | None = None,
    user_id: str = canonical_test_user_id("svc|admin", kind="service"),
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="admin@example.com",
        tenant_name="agentflow",
        principal_type=principal_type,
        token_scopes=scopes or ["agentflow:admin", "tools:write"],
        raw_token=None,
    )


@asynccontextmanager
async def _client(
    current_user: AuthenticatedPrincipal,
    *,
    raise_app_exceptions: bool = True,
) -> AsyncIterator[AsyncClient]:
    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = lambda: current_user
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous


def _server(**overrides: Any) -> McpServerRecord:
    payload = {
        "id": str(uuid.uuid4()),
        "name": "retail_demo",
        "display_name": "Retail Demo",
        "description": None,
        "icon": None,
        "endpoint_url": "https://mcpdemo.tools/mcp",
        "status": "active",
        "allowed_credential_scopes": ("tenant", "user"),
        "default_credential_scope": "tenant",
        "tenant_context_header": None,
        "last_catalog": None,
        "catalog_digest": None,
        "last_discovered_at": None,
    }
    payload.update(overrides)
    return McpServerRecord(**payload)


def _none_credential(server_id: str) -> McpCredentialRecord:
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope="tenant",
        user_id=None,
        auth_type="none",
        encrypted_payload=None,
        status="active",
    )


def _discovery() -> McpDiscoveryResult:
    input_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    tool = DiscoveredMcpTool(
        remote_tool_name="return_policy",
        title="Return Policy",
        description="Return policy",
        input_schema=input_schema,
        output_schema=None,
        digest="a" * 64,
    )
    return McpDiscoveryResult(
        server_name="mcp-retail-server",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[tool],
        catalog_digest="b" * 64,
    )


@pytest.mark.asyncio
async def test_mcp_discovery_picker_filters_policy_hidden_generated_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server()

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy(
            "test.catalog",
            hidden_tools={f"mcp_{server.name}_return_policy"},
        )

        response = await mcp_endpoint_module._discovery_response(_discovery(), server=server)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert response.tools == []


def _imported_tool_configuration(
    server_id: str,
    *,
    remote_tool_name: str = "return_policy",
    catalog_status: str = "active",
) -> dict[str, Any]:
    return {
        "display_name": "Return Policy",
        "execution_timeout": 15.0,
        "require_approval": False,
        "mcp": {
            "server_id": server_id,
            "remote_tool_name": remote_tool_name,
            "input_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "output_schema": None,
            "tool_digest": "a" * 64,
            "credential_scope_policy": "tenant_required",
            "catalog_status": catalog_status,
        },
    }


async def test_create_mcp_server_succeeds_without_leaking_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create_server(**kwargs: Any) -> McpServerRecord:
        return _server(
            name=kwargs["name"],
            display_name=kwargs["display_name"],
            icon=kwargs["icon"],
            endpoint_url=kwargs["endpoint_url"],
            auth_type=kwargs["auth_type"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
        )

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "icon": "https://example.com/datadog.svg",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "auth_type": "none",
                "allowed_credential_scopes": ["tenant"],
                "default_credential_scope": "tenant",
            },
        )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name"] == "retail_demo"
    assert body["icon"] == "https://example.com/datadog.svg"
    assert body["credentials"] == []
    assert "payload" not in body


async def test_create_mcp_server_infers_oauth_for_legacy_clients_that_omit_auth_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _create_server(**kwargs: Any) -> McpServerRecord:
        captured.update(kwargs)
        return _server(
            auth_type=kwargs["auth_type"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
        )

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async def _list_credentials(**_kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "legacy_oauth",
                "display_name": "Legacy OAuth",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "allowed_credential_scopes": ["user"],
                "default_credential_scope": "user",
                "oauth_issuer": "https://auth.example.com",
                "oauth_client_id": "legacy-client",
            },
        )

    assert response.status_code == 201, response.text
    assert captured["auth_type"] == "oauth"


async def test_create_mcp_server_normalizes_legacy_ambiguous_scopes_to_no_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _create_server(**kwargs: Any) -> McpServerRecord:
        captured.update(kwargs)
        return _server(
            auth_type=kwargs["auth_type"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
        )

    async def _list_credentials(**_kwargs: Any) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "legacy_ambiguous",
                "display_name": "Legacy Ambiguous",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "allowed_credential_scopes": ["tenant", "user"],
                "default_credential_scope": "tenant",
            },
        )

    assert response.status_code == 201, response.text
    assert captured["auth_type"] == "none"
    assert captured["allowed_credential_scopes"] == ("tenant",)
    assert captured["default_credential_scope"] == "tenant"


async def test_list_mcp_servers_batches_lookups_for_all_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    servers = [_server(name=f"server_{index}", display_name=f"Server {index}") for index in range(5)]
    principal = _principal()
    imported_counts = {server.id: index for index, server in enumerate(servers)}
    credential_summaries = {
        server.id: [
            McpCredentialSummaryRecord(
                server_id=server.id,
                credential_scope="user",
                user_id=principal.user_id,
                auth_type="oauth",
                status="active",
                background_safe=False,
                refreshable=True,
            )
        ]
        for server in servers
    }
    count_calls: list[list[str]] = []
    credential_calls: list[tuple[list[str], str | None]] = []

    async def _list_servers() -> list[McpServerRecord]:
        return servers

    async def _count_imported_tools(server_ids: list[str]) -> dict[str, int]:
        count_calls.append(server_ids)
        return imported_counts

    async def _list_visible_credentials(
        *, server_ids: list[str], user_id: str | None
    ) -> dict[str, list[McpCredentialSummaryRecord]]:
        credential_calls.append((server_ids, user_id))
        return credential_summaries

    async def _unexpected_scalar_lookup(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the list endpoint must not issue per-server lookups")

    monkeypatch.setattr(McpService, "list_servers", _list_servers)
    monkeypatch.setattr(McpService, "count_imported_tools_by_server", _count_imported_tools)
    monkeypatch.setattr(McpService, "list_visible_credential_summaries_by_server", _list_visible_credentials)
    monkeypatch.setattr(McpService, "list_imported_tools", _unexpected_scalar_lookup)
    monkeypatch.setattr(McpService, "list_credentials", _unexpected_scalar_lookup)

    async with _client(principal) as client:
        response = await client.get("/api/v1/mcp/servers")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body] == [server.id for server in servers]
    assert [item["imported_tool_count"] for item in body] == list(range(len(servers)))
    assert [item["credentials"][0]["user_id"] for item in body] == [principal.user_id] * len(servers)
    assert all("encrypted_payload" not in item["credentials"][0] for item in body)
    assert count_calls == [[server.id for server in servers]]
    assert credential_calls == [([server.id for server in servers], principal.user_id)]


async def test_list_mcp_connections_exposes_only_current_user_connection_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = _principal(
        principal_type="user",
        scopes=["tools:read"],
        user_id=canonical_test_user_id("auth0|bridge-user"),
    )
    server = _server(
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
        oauth_client_id="sensitive-client-id",
        oauth_issuer="https://private.example",
        endpoint_url="https://private.example/mcp",
    )
    own_summary = McpCredentialSummaryRecord(
        server_id=server.id,
        credential_scope="user",
        user_id=principal.user_id,
        auth_type="oauth",
        status="active",
        background_safe=False,
        refreshable=True,
    )

    async def _list_servers() -> list[McpServerRecord]:
        return [server]

    async def _list_visible_credentials(
        *, server_ids: list[str], user_id: str | None
    ) -> dict[str, list[McpCredentialSummaryRecord]]:
        assert server_ids == [server.id]
        assert user_id == principal.user_id
        return {server.id: [own_summary]}

    monkeypatch.setattr(McpService, "list_servers", _list_servers)
    monkeypatch.setattr(
        McpService,
        "list_visible_credential_summaries_by_server",
        _list_visible_credentials,
    )

    async with _client(principal) as client:
        response = await client.get("/api/v1/mcp/connections")

    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "id": server.id,
            "display_name": server.display_name,
            "description": None,
            "icon": None,
            "status": "active",
            "auth_type": "oauth",
            "credential": {
                "credential_scope": "user",
                "user_id": principal.user_id,
                "auth_type": "oauth",
                "status": "active",
                "background_safe": False,
                "refreshable": True,
            },
        }
    ]

    assert "endpoint_url" not in response.json()[0]
    assert "oauth_client_id" not in response.json()[0]


@pytest.mark.parametrize("disabled", [False, True])
async def test_unavailable_mcp_cannot_start_oauth_and_scoped_denials_are_hidden(monkeypatch, disabled):
    server = _server(
        auth_type="oauth",
        status="disabled" if disabled else "active",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    principal = _principal(principal_type="user", scopes=["tools:read"], user_id=canonical_test_user_id("mcp-user"))
    if not disabled:
        principal = principal.model_copy(
            update={
                "runtime_provider": "external",
                "runtime_scope_path": [{"provider": "external", "scopeType": "account", "scopeId": "account"}],
                "runtime_context": {
                    "effectiveConfigDetail": {
                        "resourceDecisions": [
                            {
                                "resource_type": "mcp_server",
                                "resource_id": server.id,
                                "strategy": "enablement",
                                "binding_action": "override",
                                "enabled": False,
                                "registered": True,
                                "version": "v1",
                                "scope_type": "account",
                                "scope_id": "account",
                            }
                        ]
                    }
                },
            }
        )
    monkeypatch.setattr(McpService, "get_server", AsyncMock(return_value=server))
    monkeypatch.setattr(McpService, "list_servers", AsyncMock(return_value=[server]))
    monkeypatch.setattr(
        McpService, "list_visible_credential_summaries_by_server", AsyncMock(return_value={server.id: []})
    )
    start = AsyncMock()
    monkeypatch.setattr(mcp_endpoint_module, "start_authorization", start)
    async with _client(principal) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/oauth/flows", json={})
        connections = await client.get("/api/v1/mcp/connections")
    assert response.status_code == 403
    assert response.json()["detail"] == "This MCP connection is unavailable in the current context"
    start.assert_not_awaited()
    assert connections.status_code == 200
    assert connections.json() == (
        [
            {
                "id": server.id,
                "display_name": server.display_name,
                "description": None,
                "icon": None,
                "auth_type": "oauth",
                "status": "disabled",
                "credential": None,
            }
        ]
        if disabled
        else []
    )


async def test_direct_oauth_start_binds_bridge_principal_and_agentflow_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = _principal(principal_type="user", user_id=canonical_test_user_id("auth0|bridge-user"))
    server = _server(
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    captured: dict[str, Any] = {}

    async def _get_server(server_id: str) -> McpServerRecord:
        assert server_id == server.id
        return server

    async def _start_authorization(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(
            authorization_url="https://provider.example/authorize",
            state="agentflow.nonce.signature",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "start_authorization", _start_authorization)
    monkeypatch.setattr(
        mcp_endpoint_module.settings,
        "MCP_OAUTH_PUBLIC_CALLBACK_URL",
        "https://agentflow.example.com/api/v1/mcp/oauth/callback",
    )
    monkeypatch.setattr(
        mcp_endpoint_module.settings,
        "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS",
        "https://agentflow.example.com",
    )

    async with _client(principal) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/flows",
            json={"launch_id": "00000000-0000-4000-8000-000000000001"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["flow_id"] == "agentflow.nonce.signature"
    assert captured["credential_scope"] == "user"
    assert captured["user_id"] == principal.user_id
    assert captured["direct_callback_tenant"] == principal.tenant_name
    assert str(captured["launch_id"]) == "00000000-0000-4000-8000-000000000001"
    assert captured["redirect_uri"] == "https://agentflow.example.com/api/v1/mcp/oauth/callback"


async def test_oauth_popup_launch_returns_only_provider_url_without_user_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _launch(*, launch_id: uuid.UUID) -> str:
        assert str(launch_id) == "00000000-0000-4000-8000-000000000001"
        return "https://provider.example/authorize?state=opaque"

    monkeypatch.setattr(mcp_endpoint_module, "get_oauth_launch_url", _launch)

    async with _client(None) as client:
        response = await client.get("/api/v1/mcp/oauth/launches/00000000-0000-4000-8000-000000000001")

    assert response.status_code == 200
    assert response.json() == {"authorization_url": "https://provider.example/authorize?state=opaque"}


def test_pending_projection_is_not_exposed_as_a_public_credential_status() -> None:
    credential = replace(
        _oauth_credential(str(uuid.uuid4()), scope="user", user_id=canonical_test_user_id("auth0|owner")),
        status="pending_projection",
    )

    assert mcp_endpoint_module._credential_summary_response(credential).status == "disabled"
    assert mcp_endpoint_module._credential_response(credential).status == "disabled"


async def test_direct_oauth_poll_is_visible_only_to_initiating_user(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _principal(principal_type="user", user_id=canonical_test_user_id("auth0|owner"))

    async def _status(*, state: str) -> Any:
        assert state == "flow-1"
        return SimpleNamespace(user_id=owner.user_id, credential_scope="user", flow_status="completed")

    monkeypatch.setattr(mcp_endpoint_module, "get_oauth_flow_status", _status)

    async with _client(owner) as client:
        owner_response = await client.get("/api/v1/mcp/oauth/flows/flow-1")
    assert owner_response.status_code == 200
    assert owner_response.json() == {"status": "completed"}

    intruder = _principal(principal_type="user", user_id=canonical_test_user_id("auth0|intruder"))
    async with _client(intruder) as client:
        intruder_response = await client.get("/api/v1/mcp/oauth/flows/flow-1")
    assert intruder_response.status_code == 403


async def test_direct_oauth_callback_exchanges_server_side_without_bridge_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    credential = McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server.id,
        credential_scope="user",
        user_id=canonical_test_user_id("auth0|owner"),
        auth_type="oauth",
        encrypted_payload="encrypted",
        status="active",
        oauth_grant_id=str(uuid.uuid4()),
    )
    exchanged: dict[str, Any] = {}
    projected: dict[str, Any] = {}
    provisioned: dict[str, Any] = {}
    completed: list[str] = []
    discovery = McpDiscoveryResult(
        server_name="retail_demo",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[],
        catalog_digest="a" * 64,
    )

    @asynccontextmanager
    async def _tenant_context(tenant: str) -> AsyncIterator[None]:
        assert tenant == "agentflow"
        yield

    async def _peek(*, state: str) -> Any:
        assert state == "signed-state"
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=credential.user_id,
            redirect_uri="http://test/api/v1/mcp/oauth/callback",
        )

    async def _get_server(server_id: str) -> McpServerRecord:
        assert server_id == server.id
        return server

    async def _complete(**kwargs: Any) -> Any:
        exchanged.update(kwargs)
        return SimpleNamespace(credential=credential)

    async def _complete_projection(
        **kwargs: Any,
    ) -> tuple[McpCredentialRecord, McpDiscoveryResult]:
        projected.update(kwargs)
        completed.append(kwargs["state"])
        return credential, discovery

    async def _provision(**kwargs: Any) -> None:
        provisioned.update(kwargs)

    monkeypatch.setattr(mcp_endpoint_module, "tenant_from_direct_callback_state", lambda _state: "agentflow")
    monkeypatch.setattr(mcp_endpoint_module, "tenant_context", _tenant_context)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)
    monkeypatch.setattr(mcp_endpoint_module, "_complete_user_oauth_projection", _complete_projection)
    monkeypatch.setattr(mcp_endpoint_module, "_provision_user_mcp_tools_best_effort", _provision)
    monkeypatch.setattr(mcp_endpoint_module, "headers_for_credential", lambda *_args, **_kwargs: {})

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/v1/mcp/oauth/callback",
            params={"state": "signed-state", "code": "provider-code"},
        )

    assert response.status_code == 200, response.text
    assert "window.close()" in response.text
    assert "This window will close automatically." in response.text
    assert "script-src 'nonce-" in response.headers["content-security-policy"]
    assert exchanged["credential_scope"] == "user"
    assert exchanged["user_id"] == credential.user_id
    assert exchanged["code"] == "provider-code"
    assert exchanged["background_safe"] is False
    assert projected == {
        "state": "signed-state",
        "server": server,
        "credential": credential,
        "user_id": credential.user_id,
        "headers": {},
    }
    assert completed == ["signed-state"]
    assert provisioned == {
        "server": server,
        "discovery": discovery,
        "user_id": credential.user_id,
    }


async def test_oauth_completion_stores_neutral_catalog_and_user_projection_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(
        auth_type="oauth",
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    pending = replace(
        _oauth_credential(
            server.id,
            scope="user",
            user_id=canonical_test_user_id("auth0|owner"),
        ),
        status="pending_projection",
    )
    active = replace(pending, status="active")
    discovery = _discovery()
    calls: list[str] = []

    class FakeSession:
        async def commit(self) -> None:
            calls.append("commit")

    session = FakeSession()

    class SessionContext:
        async def __aenter__(self) -> FakeSession:
            return session

        async def __aexit__(self, *_args: Any) -> None:
            return None

    async def _database() -> Any:
        return SimpleNamespace(async_session_factory=SessionContext)

    async def _discover(_url: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        assert headers == {"Authorization": "Bearer user"}
        calls.append("discover")
        return discovery

    async def _catalog(_server_id: str, **kwargs: Any) -> None:
        assert kwargs == {"discovery": discovery, "session": session}
        calls.append("catalog")

    async def _projection(**kwargs: Any) -> None:
        assert kwargs["server_id"] == server.id
        assert kwargs["user_id"] == pending.user_id
        assert kwargs["credential_grant_id"] == pending.oauth_grant_id
        assert kwargs["discovery"] is discovery
        assert kwargs["session"] is session
        calls.append("projection")

    async def _activate(**kwargs: Any) -> McpCredentialRecord:
        assert kwargs["session"] is session
        calls.append("activate")
        return active

    async def _mark_completed(*, state: str, session: Any) -> None:
        assert state == "signed-state"
        assert session is not None
        calls.append("complete")

    monkeypatch.setattr(mcp_endpoint_module, "get_database", _database)
    monkeypatch.setattr(McpService, "discover_url", _discover)
    monkeypatch.setattr(McpService, "merge_user_discovery_into_catalog", _catalog)
    monkeypatch.setattr(McpService, "replace_user_tool_access", _projection)
    monkeypatch.setattr(McpService, "activate_oauth_grant", _activate)
    monkeypatch.setattr(mcp_endpoint_module, "mark_oauth_flow_completed", _mark_completed)

    result = await mcp_endpoint_module._complete_user_oauth_projection(
        state="signed-state",
        server=server,
        credential=pending,
        user_id=pending.user_id or "",
        headers={"Authorization": "Bearer user"},
    )

    assert result == (active, discovery)
    assert calls == ["discover", "catalog", "projection", "activate", "complete", "commit"]


async def test_list_mcp_catalog_returns_only_installable_validation_statuses() -> None:
    async with _client(_principal()) as client:
        response = await client.get("/api/v1/mcp/catalog")

    assert response.status_code == 200, response.text
    body = response.json()
    by_id = {item["catalog_id"]: item for item in body["items"]}
    assert "id" not in body["items"][0]
    assert {"asana", "hubspot", "metabase", "snowflake", "unleash"}.isdisjoint(by_id)
    assert all(item["status"] in {"supported", "beta"} for item in body["items"])
    assert all(item["installable"] is True for item in body["items"])
    assert by_id["linear"]["status"] == "supported"
    assert by_id["linear"]["next_action"] == "oauth"
    assert by_id["linear"]["installable"] is True


async def test_install_mcp_catalog_supported_item_creates_server_and_returns_oauth_next_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_calls: list[dict[str, Any]] = []
    invalidated: list[str] = []

    async def _list_servers() -> list[McpServerRecord]:
        return []

    async def _create_server(**kwargs: Any) -> McpServerRecord:
        created_calls.append(kwargs)
        return _server(
            name=kwargs["name"],
            display_name=kwargs["display_name"],
            endpoint_url=kwargs["endpoint_url"],
            auth_type=kwargs["auth_type"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
        )

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "list_servers", _list_servers)
    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: invalidated.append("x"))

    async with _client(_principal()) as client:
        response = await client.post("/api/v1/mcp/catalog/linear/install", json={})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["catalog"]["catalog_id"] == "linear"
    assert "id" not in body["catalog"]
    assert body["next_action"] == "oauth"
    assert body["server"]["name"] == "linear"
    assert body["server"]["endpoint_url"] == "https://mcp.linear.app/mcp"
    assert body["provisioned_tool_names"] == []
    assert created_calls == [
        {
            "name": "linear",
            "display_name": "Linear",
            "description": "Linear's hosted MCP server for issues, projects, and workspace context.",
            "icon": "https://linear.app/favicon.ico",
            "endpoint_url": "https://mcp.linear.app/mcp",
            "auth_type": "oauth",
            "allowed_credential_scopes": ("user",),
            "default_credential_scope": "user",
            "tenant_context_header": None,
        }
    ]
    assert invalidated == ["x"]


async def test_install_mcp_catalog_blocked_item_returns_not_found_without_mutating_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _create_server(**_kwargs: Any) -> None:
        raise AssertionError("blocked catalog entries must not create MCP servers")

    async def _update_server(_server_id: str, **_kwargs: Any) -> None:
        raise AssertionError("blocked catalog entries must not update MCP servers")

    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "update_server", _update_server)

    async with _client(_principal()) as client:
        response = await client.post("/api/v1/mcp/catalog/asana/install", json={})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "MCP catalog item 'asana' not found"


async def test_install_mcp_catalog_unsupported_item_returns_not_found_without_mutating_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _create_server(**_kwargs: Any) -> None:
        raise AssertionError("unsupported catalog entries must not create MCP servers")

    async def _update_server(_server_id: str, **_kwargs: Any) -> None:
        raise AssertionError("unsupported catalog entries must not update MCP servers")

    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "update_server", _update_server)

    async with _client(_principal()) as client:
        response = await client.post("/api/v1/mcp/catalog/snowflake/install", json={})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "MCP catalog item 'snowflake' not found"


async def test_install_mcp_catalog_existing_server_updates_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _server(name="notion", display_name="Old Notion", endpoint_url="https://old.example.com/mcp")
    updated_calls: list[tuple[str, dict[str, Any]]] = []

    async def _list_servers() -> list[McpServerRecord]:
        return [existing]

    async def _update_server(server_id: str, **kwargs: Any) -> McpServerRecord:
        updated_calls.append((server_id, kwargs))
        return _server(
            id=existing.id,
            name="notion",
            display_name=kwargs["display_name"],
            endpoint_url=kwargs["endpoint_url"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
        )

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "list_servers", _list_servers)
    monkeypatch.setattr(McpService, "update_server", _update_server)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: None)

    async with _client(_principal()) as client:
        response = await client.post("/api/v1/mcp/catalog/notion/install", json={"default_credential_scope": "user"})

    assert response.status_code == 200, response.text
    assert response.json()["server"]["default_credential_scope"] == "user"
    assert updated_calls == [
        (
            existing.id,
            {
                "display_name": "Notion",
                "description": "Notion's hosted MCP server for workspace content.",
                "icon": "https://www.notion.so/images/favicon.ico",
                "endpoint_url": "https://mcp.notion.com/mcp",
                "auth_type": "oauth",
                "allowed_credential_scopes": ("user",),
                "default_credential_scope": "user",
                "tenant_context_header": None,
                "status": "active",
            },
        )
    ]


async def test_mcp_catalog_rejects_invalid_catalog_id_casing() -> None:
    async with _client(_principal()) as client:
        response = await client.get("/api/v1/mcp/catalog/Linear")

    assert response.status_code == 422, response.text


async def test_get_mcp_catalog_blocked_item_returns_not_found() -> None:
    async with _client(_principal()) as client:
        response = await client.get("/api/v1/mcp/catalog/asana")

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "MCP catalog item 'asana' not found"


async def test_get_mcp_catalog_unsupported_item_returns_not_found() -> None:
    async with _client(_principal()) as client:
        response = await client.get("/api/v1/mcp/catalog/snowflake")

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "MCP catalog item 'snowflake' not found"


async def test_create_mcp_server_rejects_http_icon_url_before_service(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create_server(**_kwargs: Any) -> McpServerRecord:
        raise AssertionError("service should not be called for an invalid icon")

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "icon": "http://example.com/icon.svg",
                "endpoint_url": "https://mcpdemo.tools/mcp",
            },
        )

    assert response.status_code == 422
    assert "icon URL must use https" in response.text


async def test_create_mcp_server_rejects_icon_query_credentials_before_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _create_server(**_kwargs: Any) -> McpServerRecord:
        raise AssertionError("service should not be called for a credential-bearing icon")

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "icon": "https://example.com/icon.svg?api_key=secret",
                "endpoint_url": "https://mcpdemo.tools/mcp",
            },
        )

    assert response.status_code == 422
    assert "icon URL query must not include credentials" in response.text


async def test_create_mcp_server_rejects_machine_without_tool_write_scope() -> None:
    async with _client(_principal(scopes=["agentflow:admin"])) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "auth_type": "none",
            },
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "Missing required tool scope: tools:write"


async def test_create_mcp_server_rejects_private_endpoint_before_service(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create_server(**_kwargs: Any) -> McpServerRecord:
        raise AssertionError("service should not be called for an unsafe endpoint")

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "local_demo",
                "display_name": "Local Demo",
                "endpoint_url": "https://127.0.0.1/mcp",
            },
        )

    assert response.status_code == 422
    assert "endpoint_url host must be public" in response.text


async def test_create_mcp_server_duplicate_maps_to_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create_server(**_kwargs: Any) -> McpServerRecord:
        raise IntegrityError("INSERT INTO mcp_servers", {}, Exception("duplicate"))

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "auth_type": "none",
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "MCP server named 'retail_demo' already exists"


async def test_discover_mcp_server_missing_server_maps_to_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(_server_id: str) -> None:
        return None

    monkeypatch.setattr(McpService, "get_server", _get_server)

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{uuid.uuid4()}/discover", json={})

    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


async def test_user_mcp_credential_requires_user_principal() -> None:
    async with _client(_principal(principal_type="machine")) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{uuid.uuid4()}/credentials",
            json={"credential_scope": "user", "auth_type": "none"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "User MCP credentials require a user principal."


@pytest.mark.parametrize(
    ("title", "annotation_title", "expected_title"),
    [
        (None, "Insights: Sales", "Insights: Sales"),
        ("Sales report", "Insights: Sales", "Sales report"),
        ("Sales report", None, "Sales report"),
        (None, None, None),
    ],
)
@pytest.mark.parametrize(("operation", "tenant_header"), [("discover", None), ("test", "X-Tenant-Id")])
async def test_discover_mcp_server_returns_catalog_contract(
    monkeypatch: pytest.MonkeyPatch,
    title: str | None,
    annotation_title: str | None,
    expected_title: str | None,
    operation: str,
    tenant_header: str | None,
) -> None:
    server = _server(auth_type="none", allowed_credential_scopes=("tenant",), tenant_context_header=tenant_header)
    remote_tool = SdkTool(
        name="insights_sales",
        title=title,
        annotations={"title": annotation_title} if annotation_title is not None else None,
        inputSchema={"type": "object"},
    )
    sdk_session = AsyncMock()
    sdk_session.__aenter__.return_value = sdk_session
    sdk_session.initialize.return_value = SimpleNamespace(
        serverInfo=SimpleNamespace(name="mcp-retail-server", version="1.0.0"), protocolVersion="2025-11-25"
    )
    sdk_session.list_tools.return_value = SimpleNamespace(tools=[remote_tool])

    @asynccontextmanager
    async def _transport(*_args: Any, **_kwargs: Any):
        headers = _kwargs["http_client"].headers
        assert "Authorization" not in headers
        if tenant_header:
            assert headers[tenant_header] == "agentflow"
        yield None, None, None

    monkeypatch.setattr(mcp_client_module, "streamable_http_client", _transport)
    monkeypatch.setattr(mcp_client_module, "ClientSession", lambda *_args: sdk_session)
    monkeypatch.setattr(mcp_client_module, "assert_url_fetch_allowed", AsyncMock(return_value=server.endpoint_url))
    saved_catalogs: list[dict[str, Any]] = []

    async def _get_server(_server_id: str, *, session=None) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        raise AssertionError("No-auth discovery must not look up a credential")

    async def _update_catalog(_server_id: str, *, discovery: McpDiscoveryResult, session=None) -> None:
        saved_catalogs.append(discovery.catalog_payload())

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    async def _provision(**_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "update_server_catalog", _update_catalog)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", staticmethod(_provision))

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/{operation}", json={})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["server_name"] == "mcp-retail-server"
    assert body["tools"][0]["remote_tool_name"] == "insights_sales"
    assert body["tools"][0]["title"] == expected_title
    assert body["tools"][0]["imported_enabled"] is False
    assert saved_catalogs[0]["tools"][0]["title"] == expected_title
    remote_tool.title = "Refreshed upstream title"
    async with _client(_principal()) as client:
        refreshed = await client.post(f"/api/v1/mcp/servers/{server.id}/{operation}", json={})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["tools"][0]["title"] == "Refreshed upstream title"
    assert refreshed.json()["tools"][0]["tool_digest"] == body["tools"][0]["tool_digest"]


@pytest.mark.parametrize("operation", ["discover", "test"])
async def test_static_header_discovery_still_requires_configured_credentials(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    server = _server(auth_type="static_headers", allowed_credential_scopes=("tenant",))

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> None:
        return None

    async def _forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Authenticated discovery must not contact the server without credentials")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "discover_server", _forbidden)

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/{operation}", json={})

    assert response.status_code == 422
    assert response.json()["detail"] == "MCP tenant credential is not configured for server 'retail_demo'"


async def test_get_mcp_server_catalog_returns_persisted_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = _discovery()
    server = _server(last_catalog=discovery.catalog_payload())

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)

    async with _client(_principal()) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server.id}/catalog")

    assert response.status_code == 200, response.text
    assert response.json()["catalog_digest"] == discovery.catalog_digest
    assert response.json()["tools"][0]["remote_tool_name"] == "return_policy"


async def test_get_mcp_server_catalog_reports_missing_persisted_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(last_catalog=None)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)

    async with _client(_principal()) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server.id}/catalog")

    assert response.status_code == 404
    assert response.json()["detail"] == "MCP server has no discovered catalog"


async def test_get_mcp_server_catalog_requires_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(last_catalog=_discovery().catalog_payload())

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)

    async with _client(_principal(scopes=["chat:read"])) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server.id}/catalog")

    assert response.status_code == 403


@pytest.mark.parametrize("route", ["discover", "test"])
@pytest.mark.parametrize("new_tools", [True, False])
async def test_discover_and_test_provision_missing_tools_to_main_agent(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    new_tools: bool,
) -> None:
    server = _server()
    discovery = _discovery()
    provision_calls: list[dict[str, Any]] = []
    invalidated: list[str] = []
    agent_cache_invalidated: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return _none_credential(server.id)

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        assert headers == {}
        return discovery

    async def _provision(**kwargs: Any) -> list[str]:
        provision_calls.append(kwargs)
        return ["mcp_retail_demo_return_policy"] if new_tools else []

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return [
            SimpleNamespace(
                id="tool-retail-return-policy",
                name="mcp_retail_demo_return_policy",
                is_active=True,
                configuration=_imported_tool_configuration(server.id),
            )
        ]

    class _FakeAgentRegistry:
        async def invalidate_cache(self, agent_id: Any = None, global_invalidation: bool = False) -> None:
            agent_cache_invalidated.append("x")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", staticmethod(_provision))
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: invalidated.append("x"))
    monkeypatch.setattr(mcp_endpoint_module, "get_agent_registry", lambda: _FakeAgentRegistry())

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/{route}", json={})

    assert response.status_code == 200, response.text
    assert len(provision_calls) == 1
    assert provision_calls[0]["server"] is server
    assert provision_calls[0]["discovery"] is discovery
    assert provision_calls[0]["credential_scope_policy"] == "tenant_required"
    assert provision_calls[0]["agent_name"] == "MainAgent"
    assert provision_calls[0]["created_by_user_id"] == canonical_test_user_id("svc|admin", kind="service")
    assert invalidated == ["x"]
    assert agent_cache_invalidated == ["x"]
    projected_tool = response.json()["tools"][0]
    assert projected_tool["imported_tool_id"] == "tool-retail-return-policy"
    assert projected_tool["imported_tool_name"] == "mcp_retail_demo_return_policy"
    assert projected_tool["imported_enabled"] is True
    assert projected_tool["catalog_status"] == "active"


async def test_import_mcp_tool_invalidates_registry_before_response(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())
    calls: list[tuple[str, str]] = []

    async def _import_tool(**kwargs: Any) -> SimpleNamespace:
        calls.append(("import", kwargs["server_id"]))
        return SimpleNamespace(
            id="tool_mcp_return_policy",
            name="return_policy",
            description="Return policy",
            source="mcp_server",
        )

    def _invalidate(reason: str) -> None:
        calls.append(("invalidate", reason))

    monkeypatch.setattr(McpService, "import_tool", _import_tool)
    monkeypatch.setattr(mcp_endpoint_module, "_invalidate_tool_registry_after_committed_mcp_mutation", _invalidate)

    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server_id}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tool_id"] == "tool_mcp_return_policy"
    assert body["source"] == "mcp_server"
    assert calls == [("import", server_id), ("invalidate", "mcp tool import")]


async def test_import_mcp_tool_rejects_non_mcp_service_source(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())
    invalidated: list[str] = []

    async def _import_tool(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            id="tool_native_return_policy",
            name="return_policy",
            description="Return policy",
            source="custom",
        )

    monkeypatch.setattr(McpService, "import_tool", _import_tool)
    monkeypatch.setattr(
        mcp_endpoint_module,
        "_invalidate_tool_registry_after_committed_mcp_mutation",
        lambda reason: invalidated.append(reason),
    )

    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server_id}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "MCP tool import returned a non-MCP source"
    assert invalidated == ["mcp tool import"]


def test_mcp_registry_invalidation_helper_invalidates_tenant_state(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: calls.append("tenant"))

    mcp_endpoint_module._invalidate_tool_registry_after_committed_mcp_mutation("mcp tool import")

    assert calls == ["tenant"]


async def test_import_mcp_tool_rejects_machine_without_tool_write_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _import_tool(**_kwargs: Any) -> None:
        raise AssertionError("service should not be called without tools:write")

    monkeypatch.setattr(McpService, "import_tool", _import_tool)

    async with _client(_principal(scopes=["agentflow:admin"])) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{uuid.uuid4()}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "Missing required tool scope: tools:write"


async def test_import_mcp_tool_invalidation_failure_returns_server_error_and_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_id = str(uuid.uuid4())
    errors: list[tuple[str, dict[str, Any]]] = []

    async def _import_tool(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            id="tool_mcp_return_policy",
            name="return_policy",
            description="Return policy",
            source="mcp_server",
        )

    def _invalidate_tenant_state() -> None:
        raise RuntimeError("registry unavailable")

    class _Logger:
        def error(self, message: str, **kwargs: Any) -> None:
            errors.append((message, kwargs))

    monkeypatch.setattr(McpService, "import_tool", _import_tool)
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", _invalidate_tenant_state)
    monkeypatch.setattr(mcp_endpoint_module, "logger", _Logger())

    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server_id}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "MCP mutation committed but tool registry invalidation failed"
    assert len(errors) == 1
    message, kwargs = errors[0]
    assert "Failed to invalidate tool registry tenant state after committed mcp tool import" in message
    assert kwargs["event"] == "mcp.tool_registry_invalidation_failed"
    assert kwargs["data"] == {"operation": "mcp tool import"}
    assert kwargs["exc_info"] is True


async def test_import_mcp_tool_unexpected_client_error_surfaces_as_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _import_tool(**_kwargs: Any) -> None:
        raise McpClientError("unexpected remote client error")

    monkeypatch.setattr(McpService, "import_tool", _import_tool)

    async with _client(_principal(), raise_app_exceptions=False) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{uuid.uuid4()}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 500


async def test_import_mcp_tool_validation_value_error_maps_to_unprocessable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _import_tool(**_kwargs: Any) -> None:
        raise ValueError("tool configuration failed validation")

    monkeypatch.setattr(McpService, "import_tool", _import_tool)

    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{uuid.uuid4()}/tools/import",
            json={"remote_tool_name": "return_policy"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "tool configuration failed validation"


async def test_update_mcp_server_domain_error_maps_to_unprocessable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _update_server(_server_id: str, **_kwargs: Any) -> None:
        raise McpServiceError("default_credential_scope must be allowed by the MCP server")

    monkeypatch.setattr(McpService, "update_server", _update_server)

    async with _client(_principal()) as client:
        response = await client.patch(
            f"/api/v1/mcp/servers/{uuid.uuid4()}",
            json={"default_credential_scope": "user"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "default_credential_scope must be allowed by the MCP server"


async def test_update_mcp_server_unexpected_type_error_surfaces_as_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _update_server(_server_id: str, **_kwargs: Any) -> None:
        raise TypeError("programmer bug")

    monkeypatch.setattr(McpService, "update_server", _update_server)

    async with _client(_principal(), raise_app_exceptions=False) as client:
        response = await client.patch(
            f"/api/v1/mcp/servers/{uuid.uuid4()}",
            json={"display_name": "Retail Demo"},
        )

    assert response.status_code == 500


async def test_delete_mcp_server_unexpected_value_error_surfaces_as_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _delete_server(_server_id: str) -> None:
        raise ValueError("programmer bug")

    monkeypatch.setattr(McpService, "delete_server", _delete_server)

    async with _client(_principal(), raise_app_exceptions=False) as client:
        response = await client.delete(f"/api/v1/mcp/servers/{uuid.uuid4()}")

    assert response.status_code == 500


async def test_create_mcp_server_with_oauth_round_trips_without_leaking_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _create_server(**kwargs: Any) -> McpServerRecord:
        captured.update(kwargs)
        return _server(
            name=kwargs["name"],
            display_name=kwargs["display_name"],
            endpoint_url=kwargs["endpoint_url"],
            auth_type=kwargs["auth_type"],
            allowed_credential_scopes=tuple(kwargs["allowed_credential_scopes"]),
            default_credential_scope=kwargs["default_credential_scope"],
            oauth_issuer=kwargs["oauth_issuer"],
            oauth_client_id=kwargs["oauth_client_id"],
            oauth_scopes=kwargs["oauth_scopes"],
            has_oauth_client_secret=kwargs["oauth_client_secret"] is not None,
        )

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    monkeypatch.setattr(McpService, "create_server", _create_server)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "auth_type": "oauth",
                "allowed_credential_scopes": ["user"],
                "default_credential_scope": "user",
                "oauth_issuer": "https://auth.tools/",
                "oauth_client_id": "client-abc",
                "oauth_client_secret": "super-secret-value",
                "oauth_scopes": "read write",
            },
        )

    assert response.status_code == 201, response.text
    # Secret reaches the service plaintext but is never serialized back.
    assert captured["oauth_client_secret"] == "super-secret-value"
    raw_body = response.text
    assert "super-secret-value" not in raw_body
    body = response.json()
    # Only the boolean flag is exposed; the write-only secret field is never serialized.
    assert "oauth_client_secret" not in body
    assert body["oauth_issuer"] == "https://auth.tools/"
    assert body["oauth_client_id"] == "client-abc"
    assert body["oauth_scopes"] == "read write"
    assert body["has_oauth_client_secret"] is True


async def test_create_mcp_server_rejects_http_oauth_issuer_before_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _create_server(**_kwargs: Any) -> McpServerRecord:
        raise AssertionError("service should not be called for an http oauth issuer")

    monkeypatch.setattr(McpService, "create_server", _create_server)

    async with _client(_principal()) as client:
        response = await client.post(
            "/api/v1/mcp/servers",
            json={
                "name": "retail_demo",
                "display_name": "Retail Demo",
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "oauth_issuer": "http://auth.tools/",
                "oauth_client_id": "client-abc",
            },
        )

    assert response.status_code == 422
    assert "oauth_issuer must use https" in response.text


async def test_patch_mcp_server_oauth_fields_round_trip_without_leaking_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _update_server(_server_id: str, **kwargs: Any) -> McpServerRecord:
        captured.update(kwargs)
        return _server(
            auth_type="oauth",
            allowed_credential_scopes=("user",),
            default_credential_scope="user",
            oauth_issuer="https://auth.tools/",
            oauth_client_id="client-xyz",
            oauth_scopes="read",
            has_oauth_client_secret=True,
        )

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    monkeypatch.setattr(McpService, "update_server", _update_server)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)
    monkeypatch.setattr(
        mcp_endpoint_module,
        "_invalidate_tool_registry_after_committed_mcp_mutation",
        lambda _reason: None,
    )

    async with _client(_principal()) as client:
        response = await client.patch(
            f"/api/v1/mcp/servers/{uuid.uuid4()}",
            json={
                "auth_type": "oauth",
                "allowed_credential_scopes": ["user"],
                "default_credential_scope": "user",
                "oauth_issuer": "https://auth.tools/",
                "oauth_client_id": "client-xyz",
                "oauth_client_secret": "rotated-secret",
                "oauth_scopes": "read",
            },
        )

    assert response.status_code == 200, response.text
    assert captured["oauth_client_secret"] == "rotated-secret"
    raw_body = response.text
    assert "rotated-secret" not in raw_body
    body = response.json()
    assert body["oauth_issuer"] == "https://auth.tools/"
    assert body["oauth_client_id"] == "client-xyz"
    assert body["has_oauth_client_secret"] is True


async def test_patch_mcp_server_with_stored_catalog_provisions_active_default_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = _discovery()
    server = _server(last_catalog=discovery.catalog_payload(), catalog_digest=discovery.catalog_digest)
    provision_calls: list[dict[str, Any]] = []
    invalidated: list[str] = []
    agent_cache_invalidated: list[str] = []

    async def _update_server(_server_id: str, **_kwargs: Any) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**kwargs: Any) -> McpCredentialRecord:
        assert kwargs["server_id"] == server.id
        assert kwargs["credential_scope"] == "tenant"
        assert kwargs["user_id"] is None
        return _none_credential(server.id)

    async def _provision(**kwargs: Any) -> list[str]:
        provision_calls.append(kwargs)
        return ["mcp_retail_demo_return_policy"]

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return [
            SimpleNamespace(
                id="tool-retail-return-policy",
                name="mcp_retail_demo_return_policy",
                is_active=True,
                configuration=_imported_tool_configuration(server.id),
            )
        ]

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    class _FakeAgentRegistry:
        async def invalidate_cache(self, agent_id: Any = None, global_invalidation: bool = False) -> None:
            agent_cache_invalidated.append("x")

    def _unexpected_registry_invalidation(_reason: str) -> None:
        raise AssertionError("provisioning already invalidates caches")

    monkeypatch.setattr(McpService, "update_server", _update_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", staticmethod(_provision))
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: invalidated.append("x"))
    monkeypatch.setattr(mcp_endpoint_module, "get_agent_registry", lambda: _FakeAgentRegistry())
    monkeypatch.setattr(
        mcp_endpoint_module,
        "_invalidate_tool_registry_after_committed_mcp_mutation",
        _unexpected_registry_invalidation,
    )

    async with _client(_principal()) as client:
        response = await client.patch(
            f"/api/v1/mcp/servers/{server.id}",
            json={"display_name": "Retail Demo"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["imported_tool_count"] == 1
    assert len(provision_calls) == 1
    assert provision_calls[0]["server"] is server
    assert provision_calls[0]["credential_scope_policy"] == "tenant_required"
    assert provision_calls[0]["agent_name"] == "MainAgent"
    assert invalidated == ["x"]
    assert agent_cache_invalidated == ["x"]


async def test_upsert_credential_rejects_oauth_auth_type_at_schema() -> None:
    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{uuid.uuid4()}/credentials",
            json={
                "credential_scope": "tenant",
                "auth_type": "oauth",
                "payload": {"tokens": {"access_token": "a", "token_type": "Bearer"}},
            },
        )

    assert response.status_code == 422


async def test_list_credentials_renders_oauth_and_needs_reauth_with_token_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_id = str(uuid.uuid4())
    expires_at = datetime(2026, 6, 12, 0, 0, 0, tzinfo=timezone.utc)

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return [
            McpCredentialRecord(
                id=str(uuid.uuid4()),
                server_id=server_id,
                credential_scope="tenant",
                user_id=None,
                auth_type="oauth",
                encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
                status="needs_reauth",
                token_expires_at=expires_at,
            )
        ]

    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server_id}/credentials")

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body) == 1
    assert body[0]["auth_type"] == "oauth"
    assert body[0]["status"] == "needs_reauth"
    assert body[0]["token_expires_at"] is not None
    # Ciphertext is never surfaced to clients.
    assert "ciphertext" not in response.text


# --------------------------------------------------------------------------- #
# OAuth start / exchange / credentials-self endpoints
# --------------------------------------------------------------------------- #

REDIRECT_URI = "https://app.example.com/mcp/oauth/callback"
ALLOWED_ORIGINS = "https://app.example.com"


def _user_principal(
    *, user_id: str = canonical_test_user_id("auth0|user"), admin: bool = False
) -> AuthenticatedPrincipal:
    """A user-token principal with an optional signed tenant-admin permission."""
    return authenticated_principal_fixture(
        user_id=user_id,
        email="user@example.com",
        tenant_name="agentflow",
        principal_type="user",
        token_use="user_exchange" if admin else None,
        token_scopes=["agentflow:admin", "tools:write"] if admin else [],
        raw_token=None,
    )


def _oauth_server(**overrides: Any) -> McpServerRecord:
    return _server(
        auth_type="oauth",
        oauth_issuer="https://auth.example.com",
        oauth_client_id="client-abc",
        **overrides,
    )


def _set_redirect_origins(monkeypatch: pytest.MonkeyPatch, value: str = ALLOWED_ORIGINS) -> None:
    from config import settings as settings_module

    monkeypatch.setattr(settings_module.settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", value)


async def test_oauth_start_persists_and_returns_url(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    _set_redirect_origins(monkeypatch)
    expires_at = datetime(2026, 6, 12, 0, 10, 0, tzinfo=timezone.utc)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    captured: dict[str, Any] = {}

    async def _start(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(
            authorization_url="https://auth.example.com/authorize?state=st&code_challenge=cc&code_challenge_method=S256",
            state="st",
            expires_at=expires_at,
        )

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "start_authorization", _start)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert "code_challenge_method=S256" in body["authorization_url"]
    assert body["state"] == "st"
    assert captured["credential_scope"] == "user"
    assert captured["user_id"] == canonical_test_user_id("auth0|alice")


async def test_oauth_start_requires_configured_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    _set_redirect_origins(monkeypatch, value="")

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _start(**_kwargs: Any) -> Any:  # pragma: no cover - must not be called
        raise AssertionError("start_authorization must not run without configured origins")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "start_authorization", _start)

    async with _client(_user_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS" in response.text


async def test_oauth_start_rejects_wrong_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    _set_redirect_origins(monkeypatch)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)

    async with _client(_user_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"redirect_uri": "https://evil.example.com/cb"},
        )

    assert response.status_code == 422
    assert "allowlist" in response.text


async def test_oauth_start_user_cannot_request_tenant_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    _set_redirect_origins(monkeypatch)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)

    # Machine principal without admin scope cannot start a tenant-scoped flow.
    non_admin = _principal(principal_type="machine", scopes=["tools:write"])
    async with _client(non_admin) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"credential_scope": "tenant", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert "always user-owned" in response.text


async def test_oauth_start_user_scope_binds_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    _set_redirect_origins(monkeypatch)
    captured: dict[str, Any] = {}

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _start(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(
            authorization_url="https://auth.example.com/authorize",
            state="st",
            expires_at=datetime(2026, 6, 12, 0, 10, 0, tzinfo=timezone.utc),
        )

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "start_authorization", _start)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"credential_scope": "user", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 200, response.text
    assert captured["credential_scope"] == "user"
    assert captured["user_id"] == canonical_test_user_id("auth0|alice")


async def test_oauth_start_rejects_scope_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server(allowed_credential_scopes=("tenant",), default_credential_scope="tenant")
    _set_redirect_origins(monkeypatch)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/start",
            json={"credential_scope": "user", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert "allowed by the MCP server" in response.text


def _oauth_credential(server_id: str, *, scope: str = "tenant", user_id: str | None = None) -> McpCredentialRecord:
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope=scope,
        user_id=user_id,
        auth_type="oauth",
        encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
        status="active",
        background_safe=scope == "tenant",
        refreshable=True,
        oauth_grant_id=str(uuid.uuid4()),
    )


async def test_oauth_exchange_persists_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=canonical_test_user_id("auth0|alice"),
            redirect_uri=REDIRECT_URI,
        )

    captured: dict[str, Any] = {}

    async def _complete(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(
            credential=_oauth_credential(server.id, scope="user", user_id=canonical_test_user_id("auth0|alice"))
        )

    projected: dict[str, Any] = {}
    provisioned: dict[str, Any] = {}
    discovery = _discovery()

    async def _complete_projection(
        **kwargs: Any,
    ) -> tuple[McpCredentialRecord, McpDiscoveryResult]:
        projected.update(kwargs)
        return kwargs["credential"], discovery

    async def _provision(**kwargs: Any) -> None:
        provisioned.update(kwargs)

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)
    monkeypatch.setattr(mcp_endpoint_module, "_complete_user_oauth_projection", _complete_projection)
    monkeypatch.setattr(mcp_endpoint_module, "_provision_user_mcp_tools_best_effort", _provision)
    monkeypatch.setattr(mcp_endpoint_module, "headers_for_credential", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: None)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "auth-code", "state": "st", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auth_type"] == "oauth"
    assert body["credential_scope"] == "user"
    assert body["status"] == "active"
    assert captured["credential_scope"] == "user"
    # Authorization code is never echoed to the client.
    assert "auth-code" not in response.text
    # A successful exchange refreshes the connected user's tool projection without
    # requiring another request from the customer app.
    assert projected["state"] == "st"
    assert projected["server"] is server
    assert projected["credential"].credential_scope == "user"
    assert projected["user_id"] == canonical_test_user_id("auth0|alice")
    assert provisioned == {
        "server": server,
        "discovery": discovery,
        "user_id": canonical_test_user_id("auth0|alice"),
    }


async def test_oauth_exchange_projection_failure_disables_only_its_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    credential = _oauth_credential(
        server.id,
        scope="user",
        user_id=canonical_test_user_id("auth0|alice"),
    )
    disabled: list[tuple[str, str]] = []
    failed: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=credential.user_id,
            redirect_uri=REDIRECT_URI,
        )

    async def _complete(**_kwargs: Any) -> Any:
        return SimpleNamespace(credential=credential)

    async def _projection_failure(**_kwargs: Any) -> McpDiscoveryResult:
        raise McpServiceError("projection write failed")

    async def _disable(*, server: McpServerRecord, credential: McpCredentialRecord) -> None:
        disabled.append((credential.id, credential.oauth_grant_id or ""))

    async def _mark_failed(*, state: str, reason: str, only_unconsumed: bool) -> None:
        assert reason == "exchange_failed"
        assert only_unconsumed is False
        failed.append(state)

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)
    monkeypatch.setattr(mcp_endpoint_module, "_complete_user_oauth_projection", _projection_failure)
    monkeypatch.setattr(mcp_endpoint_module, "_disable_failed_user_oauth_grant", _disable)
    monkeypatch.setattr(mcp_endpoint_module, "mark_oauth_flow_failed", _mark_failed)
    monkeypatch.setattr(mcp_endpoint_module, "headers_for_credential", lambda *_args, **_kwargs: {})

    async with _client(_user_principal(user_id=credential.user_id or "")) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "auth-code", "state": "st", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert disabled == [(credential.id, credential.oauth_grant_id)]
    assert failed == ["st"]


async def test_oauth_exchange_completion_guard_failure_disables_its_pending_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    credential = replace(
        _oauth_credential(
            server.id,
            scope="user",
            user_id=canonical_test_user_id("auth0|alice"),
        ),
        status="pending_projection",
    )
    disabled: list[tuple[str, str]] = []
    failed: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=credential.user_id,
            redirect_uri=REDIRECT_URI,
        )

    async def _complete(**_kwargs: Any) -> Any:
        return SimpleNamespace(credential=credential)

    async def _completion_guard_failure(**_kwargs: Any) -> McpCredentialRecord:
        raise McpOauthFlowError("OAuth flow is no longer pending")

    async def _disable(*, server: McpServerRecord, credential: McpCredentialRecord) -> None:
        disabled.append((credential.id, credential.oauth_grant_id or ""))

    async def _mark_failed(*, state: str, reason: str, only_unconsumed: bool) -> None:
        assert reason == "exchange_failed"
        assert only_unconsumed is False
        failed.append(state)

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)
    monkeypatch.setattr(mcp_endpoint_module, "_complete_user_oauth_projection", _completion_guard_failure)
    monkeypatch.setattr(mcp_endpoint_module, "_disable_failed_user_oauth_grant", _disable)
    monkeypatch.setattr(mcp_endpoint_module, "mark_oauth_flow_failed", _mark_failed)
    monkeypatch.setattr(mcp_endpoint_module, "headers_for_credential", lambda *_args, **_kwargs: {})

    async with _client(_user_principal(user_id=credential.user_id or "")) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "auth-code", "state": "st", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert disabled == [(credential.id, credential.oauth_grant_id)]
    assert failed == ["st"]


async def test_oauth_exchange_rejects_unknown_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return None

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)

    async with _client(_principal()) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "c", "state": "missing", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert "Invalid or expired" in response.text


async def test_oauth_exchange_rejects_different_user(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=canonical_test_user_id("auth0|owner"),
            redirect_uri=REDIRECT_URI,
        )

    async def _complete(**_kwargs: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("exchange must not run for a non-initiating user")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|intruder"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "c", "state": "st", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 403
    assert "initiating user" in response.text


async def test_oauth_exchange_maps_flow_error_to_redacted_422(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _peek(*, state: str) -> Any:
        return SimpleNamespace(
            server_id=server.id,
            credential_scope="user",
            user_id=canonical_test_user_id("auth0|alice"),
            redirect_uri=REDIRECT_URI,
        )

    async def _complete(**_kwargs: Any) -> Any:
        from framework.mcp.oauth_flow import McpOauthFlowError

        raise McpOauthFlowError("OAuth token exchange failed: HTTP 400")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_endpoint_module, "peek_oauth_state", _peek)
    monkeypatch.setattr(mcp_endpoint_module, "exchange_authorization_pending_completion", _complete)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.post(
            f"/api/v1/mcp/servers/{server.id}/oauth/exchange",
            json={"code": "c", "state": "st", "redirect_uri": REDIRECT_URI},
        )

    assert response.status_code == 422
    assert "HTTP 400" in response.json()["detail"]


async def test_credentials_self_returns_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())

    async def _list_credentials(*, server_id: str, user_id: str | None, **_kwargs: Any) -> list[McpCredentialRecord]:
        assert user_id == canonical_test_user_id("auth0|alice")
        return [
            _oauth_credential(server_id, scope="user", user_id=canonical_test_user_id("auth0|alice")),
            _oauth_credential(server_id, scope="tenant", user_id=None),
        ]

    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server_id}/credentials/self")

    assert response.status_code == 200, response.text
    body = response.json()
    # Only the caller's own user-scoped credential is returned (tenant row filtered out).
    assert len(body) == 1
    assert body[0]["credential_scope"] == "user"
    assert body[0]["user_id"] == canonical_test_user_id("auth0|alice")


async def test_credentials_self_empty_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return []

    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_user_principal(user_id=canonical_test_user_id("auth0|alice"))) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server_id}/credentials/self")

    assert response.status_code == 200, response.text
    assert response.json() == []


async def test_credentials_self_requires_user_principal() -> None:
    server_id = str(uuid.uuid4())
    async with _client(_principal(principal_type="machine")) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server_id}/credentials/self")

    assert response.status_code == 403


# --------------------------------------------------------------------------- #
# oauth runtime: discover refresh + reauth surfacing + needs_reauth field
# --------------------------------------------------------------------------- #


def _runtime_oauth_credential(server_id: str, *, status: str = "active", expiring: bool = True) -> McpCredentialRecord:
    from framework.mcp.credentials import encrypt_mcp_credential_payload

    token_expires_at = None
    expires_at_iso = None
    if expiring:
        token_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30)
        expires_at_iso = token_expires_at.replace(microsecond=0).isoformat() + "+00:00"
    payload: dict[str, Any] = {
        "tokens": {"access_token": "access-token-value", "token_type": "Bearer", "refresh_token": "refresh-value"},
        "client_info": {"client_id": "client-abc", "redirect_uris": ["https://app.example.com/cb"]},
        "authorization_server": "https://auth.example.com",
        "resource": "https://mcpdemo.tools/mcp",
        "token_endpoint": "https://auth.example.com/token",
    }
    if expires_at_iso is not None:
        payload["tokens"]["expires_at"] = expires_at_iso
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope="tenant",
        user_id=None,
        auth_type="oauth",
        encrypted_payload=encrypt_mcp_credential_payload(payload),
        status=status,  # type: ignore[arg-type]
        background_safe=True,
        refreshable=True,
        token_expires_at=token_expires_at,
        oauth_grant_id=str(uuid.uuid4()),
    )


@pytest.fixture(autouse=True)
def _oauth_encryption_key(monkeypatch: pytest.MonkeyPatch):
    """Pin ENCRYPTION_KEY for every test in this module.

    Several helpers encrypt credential payloads at test time; CI runs without a
    .env, and the cached service otherwise raises (or worse, passes by ordering
    luck when another module left a cached instance behind). Autouse keeps the
    module hermetic either way.
    """
    from framework.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()


async def test_discover_refreshes_expiring_runtime_oauth_credential(
    monkeypatch: pytest.MonkeyPatch, _oauth_encryption_key: None
) -> None:
    server = _oauth_server()
    expiring = _runtime_oauth_credential(server.id, expiring=True)
    refreshed = _runtime_oauth_credential(server.id, expiring=False)
    refresh_reasons: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return expiring

    async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
        refresh_reasons.append(reason)
        return refreshed

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        return _discovery()

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    async def _provision(**_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(mcp_endpoint_module, "refresh_oauth_credential", _refresh)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", staticmethod(_provision))
    monkeypatch.setattr(
        mcp_endpoint_module, "_invalidate_tool_registry_after_committed_mcp_mutation", lambda _reason: None
    )

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})

    assert response.status_code == 200, response.text
    assert refresh_reasons == ["discover_pre_call"]


async def test_discover_reauth_required_maps_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, expiring=True)

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return credential

    async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
        raise McpReauthRequiredError(server_id=server.id, server_name=server.name, credential_scope="tenant")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(mcp_endpoint_module, "refresh_oauth_credential", _refresh)

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error"] == "mcp_reauth_required"
    assert body["server_id"] == server.id
    assert body["credential_scope"] == "tenant"
    assert isinstance(body["message"], str) and "re-authorize" in body["message"]


async def test_discover_401_from_server_flips_needs_reauth_and_409(
    monkeypatch: pytest.MonkeyPatch, _oauth_encryption_key: None
) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, expiring=False)
    flipped: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return credential

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        raise McpClientError("MCP server rejected the configured credentials", status_code=401)

    async def _set_needs_reauth(*, server_id, credential_id, oauth_grant_id, session=None):  # noqa: ANN001
        assert oauth_grant_id == credential.oauth_grant_id
        flipped.append(credential_id)
        return True

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", staticmethod(_set_needs_reauth))

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})

    assert response.status_code == 409, response.text
    assert response.json()["error"] == "mcp_reauth_required"
    assert flipped == [credential.id]


async def test_discover_already_needs_reauth_credential_maps_to_409_without_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, status="needs_reauth", expiring=False)
    remote_calls: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return credential

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        remote_calls.append("discover")
        raise AssertionError("remote discovery must not run for a needs_reauth credential")

    async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
        remote_calls.append("refresh")
        raise AssertionError("refresh must not run for a needs_reauth credential")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(mcp_endpoint_module, "refresh_oauth_credential", _refresh)

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error"] == "mcp_reauth_required"
    assert body["server_id"] == server.id
    assert body["credential_scope"] == "tenant"
    assert remote_calls == []


async def test_list_credentials_renders_needs_reauth_field(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())
    active = _runtime_oauth_credential(server_id, status="active", expiring=False)
    dead = _runtime_oauth_credential(server_id, status="needs_reauth", expiring=False)

    async def _list_credentials(**_kwargs: Any) -> list[McpCredentialRecord]:
        return [active, dead]

    monkeypatch.setattr(McpService, "list_credentials", _list_credentials)

    async with _client(_principal()) as client:
        response = await client.get(f"/api/v1/mcp/servers/{server_id}/credentials")

    assert response.status_code == 200, response.text
    body = response.json()
    by_status = {item["status"]: item["needs_reauth"] for item in body}
    assert by_status == {"active": False, "needs_reauth": True}


async def test_auto_provision_discovers_and_provisions_for_active_credential(
    monkeypatch: pytest.MonkeyPatch, _oauth_encryption_key: None
) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, status="active", expiring=False)
    discovery = _discovery()
    seen: dict[str, Any] = {}
    invalidated: list[str] = []
    agent_cache_invalidated: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _discover_server(server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        seen.update({"server_id": server_id, "headers": headers})
        return discovery

    async def _provision(*, server, discovery, created_by_user_id, credential_scope_policy, agent_name):  # noqa: ANN001
        seen.update(
            {
                "provision_discovery": discovery,
                "created_by_user_id": created_by_user_id,
                "credential_scope_policy": credential_scope_policy,
                "agent_name": agent_name,
            }
        )
        return ["mcp__return_policy"]

    class _FakeAgentRegistry:
        async def invalidate_cache(self, agent_id: Any = None, global_invalidation: bool = False) -> None:
            agent_cache_invalidated.append("x")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "provision_catalog_tools_to_agent", staticmethod(_provision))
    monkeypatch.setattr(mcp_endpoint_module.tool_registry, "invalidate_tenant_state", lambda: invalidated.append("x"))
    monkeypatch.setattr(mcp_endpoint_module, "get_agent_registry", lambda: _FakeAgentRegistry())

    await mcp_endpoint_module._auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=credential,
        tenant_id="agentflow",
        actor_user_id=canonical_test_user_id("auth0|admin"),
    )

    # Discovery connects with the credential's resolved auth header, then hands the catalog
    # off to provisioning targeted at MainAgent with the tenant-scoped policy.
    assert seen["headers"]["Authorization"] == "Bearer access-token-value"
    assert seen["provision_discovery"] is discovery
    assert seen["created_by_user_id"] == canonical_test_user_id("auth0|admin")
    assert seen["credential_scope_policy"] == "tenant_required"
    assert seen["agent_name"] == "MainAgent"
    # A non-empty provision result must refresh BOTH caches so MainAgent actually sees the new
    # tools: the tool registry tenant state AND the cached agent instance.
    assert invalidated == ["x"]
    assert agent_cache_invalidated == ["x"]


async def test_user_oauth_connection_updates_only_that_users_tool_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server(
        allowed_credential_scopes=("user",),
        default_credential_scope="user",
    )
    credential = _oauth_credential(
        server.id,
        scope="user",
        user_id=canonical_test_user_id("auth0|member"),
    )
    projected: dict[str, Any] = {}

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _discover_user(server_id: str, **kwargs: Any) -> McpDiscoveryResult:
        projected.update({"server_id": server_id, **kwargs})
        return _discovery()

    async def _forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a regular user OAuth connection must not mutate the tenant catalog or agent")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "discover_user_tools", _discover_user)
    monkeypatch.setattr(McpService, "discover_server", _forbidden)
    monkeypatch.setattr(mcp_endpoint_module, "_provision_mcp_discovery_to_main_agent", _forbidden)
    monkeypatch.setattr(mcp_endpoint_module, "headers_for_credential", lambda *_args, **_kwargs: {})

    await mcp_endpoint_module._auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=credential,
        tenant_id="agentflow",
        actor_user_id=credential.user_id or "",
    )

    assert projected == {
        "server_id": server.id,
        "user_id": credential.user_id,
        "credential_grant_id": credential.oauth_grant_id,
        "headers": {},
    }


async def test_auto_provision_skips_inactive_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, status="needs_reauth", expiring=False)

    async def _get_server(_server_id: str) -> McpServerRecord:  # pragma: no cover - must not run
        raise AssertionError("inactive credential must not reach server lookup or discovery")

    monkeypatch.setattr(McpService, "get_server", _get_server)

    # Returns without touching get_server/discover/provision for a non-active credential.
    await mcp_endpoint_module._auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=credential,
        tenant_id="agentflow",
        actor_user_id=canonical_test_user_id("auth0|admin"),
    )


async def test_auto_provision_swallows_discovery_failure(
    monkeypatch: pytest.MonkeyPatch, _oauth_encryption_key: None
) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, status="active", expiring=False)
    flipped: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        raise McpClientError("remote unreachable", status_code=503)

    async def _set_needs_reauth(*, server_id, credential_id, oauth_grant_id, session=None):  # noqa: ANN001
        assert oauth_grant_id == credential.oauth_grant_id
        flipped.append(credential_id)
        return True

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", staticmethod(_set_needs_reauth))

    # A committed credential write must never be turned into an error by best-effort
    # provisioning; a non-401 failure also leaves the credential untouched.
    await mcp_endpoint_module._auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=credential,
        tenant_id="agentflow",
        actor_user_id=canonical_test_user_id("auth0|admin"),
    )
    assert flipped == []


async def test_auto_provision_401_flips_needs_reauth(
    monkeypatch: pytest.MonkeyPatch, _oauth_encryption_key: None
) -> None:
    server = _oauth_server()
    credential = _runtime_oauth_credential(server.id, status="active", expiring=False)
    flipped: list[str] = []

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        raise McpClientError("MCP server rejected the configured credentials", status_code=401)

    async def _set_needs_reauth(*, server_id, credential_id, oauth_grant_id, session=None):  # noqa: ANN001
        assert oauth_grant_id == credential.oauth_grant_id
        flipped.append(credential_id)
        return True

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", staticmethod(_set_needs_reauth))

    await mcp_endpoint_module._auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=credential,
        tenant_id="agentflow",
        actor_user_id=canonical_test_user_id("auth0|admin"),
    )

    # A 401 during auto-provision flags the oauth grant for reauth, same as /discover.
    assert flipped == [credential.id]


class _FakeAgentCatalogDb:
    def __init__(self, agent_id: str | None, assigned: list[tuple[str, str]]) -> None:
        self._agent_id = agent_id
        self._assigned = assigned

    async def get_agent_by_name(self, name: str) -> Any:
        return None if self._agent_id is None else SimpleNamespace(id=self._agent_id, name=name)

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str, config: Any = None) -> bool:
        self._assigned.append((agent_id, tool_name))
        return True


async def test_provision_catalog_tools_imports_enables_and_assigns_new_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    discovery = _discovery()  # one tool: remote_tool_name="return_policy"
    enabled: list[str] = []
    assigned: list[tuple[str, str]] = []

    async def _get_database() -> _FakeAgentCatalogDb:
        return _FakeAgentCatalogDb("agent-main", assigned)

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:
        return []

    async def _import_tool(*, remote_tool_name, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=f"tool-{remote_tool_name}", name=f"mcp__{remote_tool_name}")

    async def _set_tool_active(tool_id: str, enabled_flag: bool) -> Any:
        enabled.append(tool_id)
        return SimpleNamespace(id=tool_id)

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    monkeypatch.setattr(McpService, "import_tool", staticmethod(_import_tool))
    monkeypatch.setattr("framework.services.tool_service.ToolService.set_tool_active", _set_tool_active)

    provisioned = await McpService.provision_catalog_tools_to_agent(
        server=server,
        discovery=discovery,
        created_by_user_id=canonical_test_user_id("auth0|admin"),
        credential_scope_policy="tenant_required",
        agent_name="MainAgent",
    )

    assert provisioned == ["mcp__return_policy"]
    assert enabled == ["tool-return_policy"]  # globally enabled
    assert assigned == [("agent-main", "tool-return_policy")]  # assigned to MainAgent by immutable catalog ID


async def test_provision_catalog_tools_skips_already_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    discovery = _discovery()  # one tool: remote_tool_name="return_policy"
    assigned: list[tuple[str, str]] = []

    async def _get_database() -> _FakeAgentCatalogDb:
        return _FakeAgentCatalogDb("agent-main", assigned)

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:
        return [
            SimpleNamespace(
                id="tool-return-policy",
                configuration=_imported_tool_configuration(server.id),
            )
        ]

    async def _import_tool(**_kwargs: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("an already-imported tool must not be re-imported")

    async def _set_tool_active(_tool_id: str, _enabled_flag: bool) -> Any:  # pragma: no cover - must not run
        raise AssertionError("an already-imported tool must not be re-enabled")

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    monkeypatch.setattr(McpService, "import_tool", staticmethod(_import_tool))
    monkeypatch.setattr("framework.services.tool_service.ToolService.set_tool_active", _set_tool_active)

    provisioned = await McpService.provision_catalog_tools_to_agent(
        server=server,
        discovery=discovery,
        created_by_user_id=canonical_test_user_id("auth0|admin"),
        credential_scope_policy="tenant_required",
        agent_name="MainAgent",
    )

    # Already-imported tools are left untouched so admin enable/assign overrides survive reconnect.
    assert provisioned == []
    assert assigned == []


async def test_provision_catalog_tools_skips_policy_hidden_generated_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    assigned: list[tuple[str, str]] = []

    async def _get_database() -> _FakeAgentCatalogDb:
        return _FakeAgentCatalogDb("agent-main", assigned)

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:
        return []

    async def _import_tool(**_kwargs: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("a policy-hidden tool must not be imported")

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    monkeypatch.setattr(McpService, "import_tool", staticmethod(_import_tool))
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy(
            "test.catalog",
            hidden_tools={f"mcp_{server.name}_return_policy"},
        )
        provisioned = await McpService.provision_catalog_tools_to_agent(
            server=server,
            discovery=_discovery(),
            created_by_user_id=canonical_test_user_id("auth0|admin"),
            credential_scope_policy="tenant_required",
            agent_name="MainAgent",
        )
    finally:
        extension_contribution_registry.restore(snapshot)

    assert provisioned == []
    assert assigned == []


async def test_provision_catalog_tools_rejects_malformed_imported_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()

    async def _get_database() -> _FakeAgentCatalogDb:
        return _FakeAgentCatalogDb("agent-main", [])

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:
        return [
            SimpleNamespace(
                id="malformed-tool",
                configuration={"mcp": {"remote_tool_name": "return_policy"}},
            )
        ]

    async def _import_tool(**_kwargs: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("malformed stored rows must fail before provisioning")

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    monkeypatch.setattr(McpService, "import_tool", staticmethod(_import_tool))

    with pytest.raises(McpServiceError, match="malformed-tool.*Missing configuration.mcp keys"):
        await McpService.provision_catalog_tools_to_agent(
            server=server,
            discovery=_discovery(),
            created_by_user_id=canonical_test_user_id("auth0|admin"),
            credential_scope_policy="tenant_required",
            agent_name="MainAgent",
        )


async def test_provision_catalog_tools_returns_empty_when_agent_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _oauth_server()
    discovery = _discovery()

    async def _get_database() -> _FakeAgentCatalogDb:
        return _FakeAgentCatalogDb(None, [])

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:  # pragma: no cover - must not run
        raise AssertionError("must short-circuit before listing tools when the agent is absent")

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))

    provisioned = await McpService.provision_catalog_tools_to_agent(
        server=server,
        discovery=discovery,
        created_by_user_id=canonical_test_user_id("auth0|admin"),
        credential_scope_policy="tenant_required",
        agent_name="MissingAgent",
    )

    assert provisioned == []


async def test_provision_catalog_tools_continues_when_one_tool_fails_to_assign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _oauth_server()
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    discovery = McpDiscoveryResult(
        server_name="srv",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[
            DiscoveredMcpTool("alpha", "Alpha", "a", schema, None, "a" * 64),
            DiscoveredMcpTool("beta", "Beta", "b", schema, None, "b" * 64),
        ],
        catalog_digest="c" * 64,
    )
    enabled: list[str] = []
    assigned: list[tuple[str, str]] = []

    class _FailingAssignDb:
        async def get_agent_by_name(self, name: str) -> Any:
            return SimpleNamespace(id="agent-main", name=name)

        async def assign_tool_to_agent(self, agent_id: str, tool_id: str, config: Any = None) -> bool:
            if tool_id == "tool-alpha":
                raise RuntimeError("agent_tools constraint violation")
            assigned.append((agent_id, tool_id))
            return True

    async def _get_database() -> _FailingAssignDb:
        return _FailingAssignDb()

    async def _list_imported_tools(_server_id: str, **_kwargs: Any) -> list[Any]:
        return []

    async def _import_tool(*, remote_tool_name, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=f"tool-{remote_tool_name}", name=f"mcp__{remote_tool_name}")

    async def _set_tool_active(tool_id: str, enabled_flag: bool) -> Any:
        enabled.append(tool_id)
        return SimpleNamespace(id=tool_id)

    monkeypatch.setattr("framework.mcp.service.get_database", _get_database)
    monkeypatch.setattr(McpService, "list_imported_tools", staticmethod(_list_imported_tools))
    monkeypatch.setattr(McpService, "import_tool", staticmethod(_import_tool))
    monkeypatch.setattr("framework.services.tool_service.ToolService.set_tool_active", _set_tool_active)

    provisioned = await McpService.provision_catalog_tools_to_agent(
        server=server,
        discovery=discovery,
        created_by_user_id=canonical_test_user_id("auth0|admin"),
        credential_scope_policy="tenant_required",
        agent_name="MainAgent",
    )

    # 'alpha' is imported + enabled but its assign fails; the batch must not abort, 'alpha'
    # must not be reported as provisioned, and 'beta' must still land.
    assert provisioned == ["mcp__beta"]
    assert enabled == ["tool-alpha", "tool-beta"]
    assert assigned == [("agent-main", "tool-beta")]
