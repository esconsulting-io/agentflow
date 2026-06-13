from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.exc import IntegrityError

from app.asgi import app
from app.endpoints import mcp as mcp_endpoint_module
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.mcp.client import DiscoveredMcpTool, McpClientError, McpDiscoveryResult
from framework.mcp.credentials import McpCredentialRecord
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService, McpServiceError

pytestmark = pytest.mark.unit


def _principal(
    *,
    principal_type: str = "machine",
    scopes: list[str] | None = None,
    user_id: str = "auth0|admin",
) -> Auth0User:
    return Auth0User(
        auth0_user_id=user_id,
        email="admin@example.com",
        tenant_name="agentflow",
        principal_type=principal_type,
        token_scopes=scopes or ["agentflow:admin", "tools:write"],
        raw_token=None,
    )


@asynccontextmanager
async def _client(
    current_user: Auth0User,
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


async def test_create_mcp_server_succeeds_without_leaking_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create_server(**kwargs: Any) -> McpServerRecord:
        return _server(
            name=kwargs["name"],
            display_name=kwargs["display_name"],
            icon=kwargs["icon"],
            endpoint_url=kwargs["endpoint_url"],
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


async def test_discover_mcp_server_returns_catalog_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()

    async def _get_server(_server_id: str) -> McpServerRecord:
        return server

    async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
        return _none_credential(server.id)

    async def _discover_server(_server_id: str, *, headers: dict[str, str]) -> McpDiscoveryResult:
        assert headers == {}
        return _discovery()

    async def _list_imported_tools(_server_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    monkeypatch.setattr(McpService, "discover_server", _discover_server)
    monkeypatch.setattr(McpService, "list_imported_tools", _list_imported_tools)

    async with _client(_principal()) as client:
        response = await client.post(f"/api/v1/mcp/servers/{server.id}/discover", json={})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["server_name"] == "mcp-retail-server"
    assert body["tools"][0]["remote_tool_name"] == "return_policy"
    assert body["tools"][0]["imported_enabled"] is False


async def test_import_mcp_tool_invalidates_registry_before_response(monkeypatch: pytest.MonkeyPatch) -> None:
    server_id = str(uuid.uuid4())
    calls: list[tuple[str, str]] = []

    async def _import_tool(**kwargs: Any) -> SimpleNamespace:
        calls.append(("import", kwargs["server_id"]))
        return SimpleNamespace(
            id="tool_mcp_return_policy",
            name="return_policy",
            description="Return policy",
            tool_type="mcp",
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
    assert response.json()["tool_id"] == "tool_mcp_return_policy"
    assert calls == [("import", server_id), ("invalidate", "mcp tool import")]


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
            tool_type="mcp",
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
