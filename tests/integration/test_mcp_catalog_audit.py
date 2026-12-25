"""MCP server authoring cannot commit without its signed-actor, content-free audit event."""

import json
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import mcp_servers
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import get_async_session
from agentflow_core.mcp import oauth_config, service as mcp_service
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.service import McpService
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def configured_mcp_oauth(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    monkeypatch.setattr(
        oauth_config.settings,
        "MCP_OAUTH_PUBLIC_CALLBACK_URL",
        "https://agentflow.audit.example/api/v1/mcp/oauth/callback",
    )
    monkeypatch.setattr(oauth_config.settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "https://agentflow.audit.example")
    monkeypatch.setattr(oauth_config.settings, "MCP_OAUTH_COMPLETION_ORIGINS", "https://app.audit.example")
    yield
    get_encryption_service.cache_clear()


async def test_mcp_server_crud_audit_is_atomic_and_never_retains_oauth_secret(
    processing_tenant, configured_mcp_oauth, monkeypatch
):
    principal = authenticated_principal_fixture(
        user_id="mcp-audit-admin",
        tenant_name=processing_tenant,
        principal_type="machine",
        token_scopes=["agentflow:admin", "tools:write"],
    )
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(mcp_servers.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    payload = {
        "name": "audit_" + uuid.uuid4().hex[:12],
        "display_name": "Audit server",
        "endpoint_url": "https://mcp.example.com/mcp",
        "auth_type": "oauth",
        "oauth_issuer": "https://oauth.example.com",
        "oauth_client_id": "client-id",
        "oauth_client_secret": "never-retain-this-private-client-secret",
    }
    audit = mcp_service.record_catalog_mutation
    rejected_audits = []

    async def unavailable(*args, **kwargs):
        rejected_audits.append(kwargs["action"])
        raise RuntimeError("Audit store unavailable")

    async def audit_rows(server_id):
        async with get_async_session() as session:
            return (
                (
                    await session.execute(
                        text("""SELECT actor_user_id, tenant_name, action, "before", "after"
                FROM admin_audit_events WHERE resource_id=:id ORDER BY created_at, id"""),
                        {"id": server_id},
                    )
                )
                .mappings()
                .all()
            )

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        monkeypatch.setattr(mcp_service, "record_catalog_mutation", unavailable)
        failed = await client.post("/api/v1/mcp-servers", json=payload)
        assert failed.status_code == 500
        assert rejected_audits == ["mcp_server.create"]
        assert await McpService.list_server_summaries(name=payload["name"], include_unavailable=True) == []
        monkeypatch.setattr(mcp_service, "record_catalog_mutation", audit)
        created = await client.post("/api/v1/mcp-servers", json=payload)
        assert created.status_code == 201, created.text
        server_id = created.json()["id"]
        try:
            events = await audit_rows(server_id)
            assert len(events) == 1 and events[0]["action"] == "mcp_server.create"
            assert events[0]["actor_user_id"] == principal.user_id and events[0]["tenant_name"] == processing_tenant
            assert events[0]["before"] is None and len(events[0]["after"]["definition_sha256"]) == 64
            assert payload["oauth_client_secret"] not in json.dumps([dict(event) for event in events])
            server = await McpService.get_server(server_id)
            discovery = McpDiscoveryResult(
                "audit",
                "1",
                "2025-11-25",
                [DiscoveredMcpTool("read", "Read", "Read", {"type": "object"}, None, "a" * 64)],
                "b" * 64,
            )
            await McpService.update_server_catalog(server_id, discovery=discovery, expected_server=server)
            imported = await McpService.import_tool(
                server_id=server_id,
                remote_tool_name="read",
                created_by_user_id=principal.user_id,
            )
            monkeypatch.setattr(mcp_service, "record_catalog_mutation", unavailable)
            changed = await client.patch(f"/api/v1/mcp-servers/{server_id}", json={"display_name": "Changed"})
            assert changed.status_code == 500
            assert (await McpService.get_server(server_id)).display_name == "Audit server"
            removed = await client.delete(f"/api/v1/mcp-servers/{server_id}")
            assert removed.status_code == 500
            assert await McpService.get_server(server_id) is not None
            assert [tool.id for tool in await McpService.list_imported_tools(server_id)] == [imported.id]
            assert len(await audit_rows(server_id)) == 1
            assert rejected_audits == ["mcp_server.create", "mcp_server.update", "mcp_server.delete"]
            monkeypatch.setattr(mcp_service, "record_catalog_mutation", audit)
            changed = await client.patch(f"/api/v1/mcp-servers/{server_id}", json={"display_name": "Changed"})
            assert changed.status_code == 200, changed.text
            removed = await client.delete(f"/api/v1/mcp-servers/{server_id}")
            assert removed.status_code == 204, removed.text
            assert await McpService.get_server(server_id) is None
            assert await McpService.list_imported_tools(server_id, include_deleted=True) == []
            events = await audit_rows(server_id)
            assert [event["action"] for event in events] == [
                "mcp_server.create",
                "mcp_server.update",
                "mcp_server.delete",
            ]
            assert events[1]["before"]["definition_sha256"] != events[1]["after"]["definition_sha256"]
            assert events[2]["after"] is None
            assert payload["oauth_client_secret"] not in json.dumps([dict(event) for event in events])
        finally:
            await McpService.delete_server(server_id)
