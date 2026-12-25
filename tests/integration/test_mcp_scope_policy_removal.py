"""Credential ownership survives scope-policy removal, and annotation trust never rewrites approvals."""

from dataclasses import asdict
from importlib import import_module
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import httpx2
import pytest
from sqlalchemy import text

from agentflow_core.database.connection import get_async_session
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import index_imported_mcp_tools
from agentflow_core.provider_catalog.mcp_catalog import get_mcp_catalog_manifest
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.mcp_wire import wire
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]
USER = canonical_test_user_id("mcp-migration-user")


def _migration(connection, revision: str, direction: str) -> None:
    module = import_module(f"agentflow_core.migrations.versions.{revision}")
    original = module.op
    module.op = Operations(MigrationContext.configure(connection))
    try:
        getattr(module, direction)()
    finally:
        module.op = original


async def test_scope_removal_upgrade_preserves_credential_ciphertext_and_approved_tool_configuration(
    owned_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    credentials = []
    tools = []
    for auth in ("none", "static_headers", "oauth"):
        server = await McpService.create_server(
            name=f"migration_{auth}_{uuid4().hex[:8]}",
            display_name=auth,
            endpoint_url="https://mcp.example.com/mcp",
            auth_type=auth,
        )
        assert "allowed_credential_scopes" not in asdict(server)
        assert "default_credential_scope" not in asdict(server)
        if auth != "none":
            payload = (
                {"headers": {"Authorization": "Bearer static-token"}}
                if auth == "static_headers"
                else {"tokens": {"access_token": "oauth-token", "token_type": "Bearer"}}
            )
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="tenant" if auth == "static_headers" else "user",
                user_id=None if auth == "static_headers" else USER,
                auth_type=auth,
                payload=payload,
            )
            credentials.append((server, credential))
        tool = await ToolService.create_mcp_tool(
            user_id=USER,
            name=f"mcp_{server.name}_read",
            description="approved",
            require_approval=False,
            mcp_config={
                "server_id": server.id,
                "remote_tool_name": "read",
                "input_schema": {"type": "object"},
                "output_schema": None,
                "tool_digest": "a" * 64,
                "catalog_status": "needs_review",
            },
        )
        tools.append(tool)
    async with get_async_session() as session, session.begin():
        connection = await session.connection()
        await connection.run_sync(_migration, "0439_remove_mcp_credential_scope_policy", "downgrade")
        legacy = (
            await session.execute(
                text("SELECT configuration->'mcp'->>'credential_scope_policy' FROM tools WHERE id = :id"),
                {"id": tools[-1].id},
            )
        ).scalar_one()
        assert legacy == "user_required"
        before = (
            await session.execute(text("SELECT id, encrypted_payload, oauth_grant_id FROM mcp_credentials ORDER BY id"))
        ).all()
        await connection.run_sync(_migration, "0439_remove_mcp_credential_scope_policy", "upgrade")
        after = (
            await session.execute(text("SELECT id, encrypted_payload, oauth_grant_id FROM mcp_credentials ORDER BY id"))
        ).all()
        assert before == after
    for tool in tools:
        restored = await ToolService.get_tool(tool.id)
        assert restored.configuration == tool.configuration
    for server, credential in credentials:
        restored = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope=credential.credential_scope, user_id=credential.user_id
        )
        assert restored.encrypted_payload == credential.encrypted_payload
        assert restored.oauth_grant_id == credential.oauth_grant_id
    with pytest.raises(McpServiceError, match="requires a user-scoped oauth credential"):
        await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="tenant",
            user_id=None,
            auth_type="oauth",
            payload={"tokens": {"access_token": "x", "token_type": "Bearer"}},
        )
    get_encryption_service.cache_clear()


@pytest.mark.parametrize(
    "kind", ["curated", "custom", "custom_trusted", "curated_lookalike", "custom_trusted_no_identity"]
)
async def test_import_approval_defaults_apply_only_to_new_tools_from_trusted_read_only_hints(
    owned_tenant, kind, monkeypatch
) -> None:
    manifest = get_mcp_catalog_manifest("linear")
    server = await McpService.create_server(
        name=manifest.server_name if kind in {"curated", "curated_lookalike"} else f"custom_{uuid4().hex[:8]}",
        display_name="Approval defaults",
        endpoint_url=manifest.endpoint_url if kind == "curated" else "https://custom.example.com/mcp",
        auth_type="oauth",
        trust_read_only_hints=kind in {"custom_trusted", "custom_trusted_no_identity"},
    )
    hints = [
        ("read", {"readOnlyHint": True}),
        ("explicit_safe_read", {"readOnlyHint": True, "destructiveHint": False}),
        ("write", {"readOnlyHint": False}),
        ("destructive", {"readOnlyHint": True, "destructiveHint": True}),
    ]
    raw_tools = [
        {"name": name, "description": name, "title": name, "inputSchema": {"type": "object"}, "annotations": annotation}
        for name, annotation in hints
    ]

    async def intercept(request, payload):
        if payload.get("method") == "server/discover" and kind == "custom_trusted_no_identity":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "resultType": "complete",
                        "supportedVersions": ["2026-07-28"],
                        "capabilities": {"tools": {}},
                        "ttlMs": 1000,
                        "cacheScope": "private",
                    },
                },
            )
        if payload.get("method") == "tools/list":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"resultType": "complete", "ttlMs": 1000, "cacheScope": "private", "tools": raw_tools},
                },
            )

    async with wire(monkeypatch, intercept=intercept):
        discovery = await McpService.discover_url(server.endpoint_url)
    await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
    await McpService.import_catalog_tools(server=server, created_by_user_id=USER)
    imported = index_imported_mcp_tools(await McpService.list_imported_tools(server.id))
    assert {name: row.configuration["require_approval"] for name, row in imported.items()} == {
        "read": kind not in {"curated", "custom_trusted", "custom_trusted_no_identity"},
        "explicit_safe_read": kind not in {"curated", "custom_trusted", "custom_trusted_no_identity"},
        "write": True,
        "destructive": True,
    }
    approved_catalog = (await McpService.get_server(server.id)).last_catalog
    if kind == "custom_trusted_no_identity":
        from agentflow_core.app.endpoints.mcp_server_provisioning import _stored_catalog_discovery

        stored = _stored_catalog_discovery(await McpService.get_server(server.id))
        assert stored is not None and stored.server_name is None
        assert approved_catalog["server_name"] is None and discovery.server_name is None
    raw_tools.append(
        {"name": "coerced_write", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": "true"}}
    )
    async with wire(monkeypatch, intercept=intercept):
        with pytest.raises(McpClientError, match="readOnlyHint must be a boolean"):
            proposed = await McpService.discover_url(server.endpoint_url)
            await McpService.update_server_catalog(server.id, discovery=proposed, expected_server=server)
            await McpService.import_catalog_tools(server=server, created_by_user_id=USER)
    assert (await McpService.get_server(server.id)).last_catalog == approved_catalog
    assert index_imported_mcp_tools(await McpService.list_imported_tools(server.id)) == imported
    await ToolService.update_tool(imported["read"].tool.id, configuration_patch={"require_approval": True})
    server = await McpService.update_server(server.id, trust_read_only_hints=True)
    assert server.trust_read_only_hints is True
    await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
    assert await McpService.import_catalog_tools(server=server, created_by_user_id=USER) == []
    assert (await ToolService.get_tool(imported["read"].tool.id)).configuration["require_approval"] is True
