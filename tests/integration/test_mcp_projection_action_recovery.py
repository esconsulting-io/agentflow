"""Delayed first discovery resolves only its durable, current-grant card after flow cleanup."""

from datetime import timedelta
import json
from uuid import uuid4

import httpx2
import pytest
import sqlalchemy as sa

from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.integrations.action_requests import parse_action_request_id
from agentflow_core.integrations.mcp_projection_refresh import refresh_user_projection
from agentflow_core.mcp import client as mcp_client
from agentflow_core.mcp.service import McpService
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.integration.test_integration_action_completion import card as card

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("matching_grant", [True, False])
async def test_first_projection_recovers_only_current_bound_card_after_flow_cleanup(card, monkeypatch, matching_grant):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    server_id = card.entry_id.removeprefix("mcp:")
    try:
        from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules

        register_runtime_catalog_modules()
        await tenant_tools.sync_system_tools_to_db(card.db)
        server = await McpService.update_server(server_id, auth_type="oauth")
        credential = await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="user",
            user_id=card.user_id,
            auth_type="oauth",
            status="pending_projection",
            payload={
                "resource": server.oauth_resource_indicator,
                "tokens": {"access_token": "delayed-grant-token", "token_type": "Bearer"},
            },
        )
        binding_grant = credential.oauth_grant_id if matching_grant else str(uuid4())
        flow_id = f"expired-first-discovery-{uuid4()}"
        async with card.db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE agent_mcp_servers SET initial_import_pending=true WHERE agent_id=:agent"),
                {"agent": card.agent_id},
            )
            await session.execute(
                sa.text("""UPDATE integration_action_requests SET action_flow_id=:flow,
                action_entry_id=:entry,credential_grant_id=CAST(:grant AS uuid) WHERE id=:id"""),
                {
                    "flow": flow_id,
                    "entry": card.entry_id,
                    "grant": binding_grant,
                    "id": parse_action_request_id(card.request_id),
                },
            )
            await session.execute(
                sa.text("""INSERT INTO oauth_flow_states(state_hash,flow_kind,server_id,user_id,
                redirect_uri,payload,expires_at,consumed_at,flow_status,credential_grant_id)
                VALUES (encode(sha256(convert_to(:flow,'UTF8')),'hex'),'mcp_server',:server,:user,
                'https://app.example.com/callback','{}',:expires,:consumed,'pending',:grant)"""),
                {
                    "flow": flow_id,
                    "server": server.id,
                    "user": card.user_id,
                    "grant": binding_grant,
                    "expires": utc_now_aware() - timedelta(minutes=1),
                    "consumed": utc_now_aware() - timedelta(minutes=2),
                },
            )
            # Flow state is ephemeral: older cleanup or restoration may already have pruned it.
            await session.execute(
                sa.text("DELETE FROM oauth_flow_states WHERE expires_at<:now"), {"now": utc_now_aware()}
            )
            assert (
                await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM oauth_flow_states "
                        "WHERE state_hash=encode(sha256(convert_to(:id,'UTF8')),'hex')"
                    ),
                    {"id": flow_id},
                )
                == 0
            )

        def remote(request):
            assert request.headers.get("authorization") == "Bearer delayed-grant-token"
            if request.method == "GET":
                return httpx2.Response(405)
            body = json.loads(request.content)
            if "id" not in body:
                return httpx2.Response(202)
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "delayed", "version": "1"},
                }
            elif body["method"] == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "lookup",
                            "description": "Read workspace documents",
                            "inputSchema": {"type": "object"},
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                }
            else:
                return httpx2.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "Method not found"}},
                )
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        async def allow(url):
            assert url == server.endpoint_url
            return url

        monkeypatch.setattr(mcp_client, "public_http2_transport", lambda: httpx2.MockTransport(remote))
        monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", allow)
        await refresh_user_projection(
            server=server, credential=credential, tenant_id=card.tenant, reason="delayed-first-discovery"
        )
        async with card.db.async_session_factory() as session:
            status = await session.scalar(
                sa.text("SELECT status FROM mcp_credentials WHERE id=:id"), {"id": credential.id}
            )
            assert status == "active"
            assert not await session.scalar(
                sa.text("SELECT initial_import_pending FROM agent_mcp_servers WHERE agent_id=:id"),
                {"id": card.agent_id},
            )
            action = (
                await session.execute(
                    sa.text("SELECT resolved_at,connected_part_id FROM integration_action_requests WHERE id=:id"),
                    {"id": parse_action_request_id(card.request_id)},
                )
            ).one()
            assert (action.resolved_at is not None) == matching_grant
            assert (action.connected_part_id is not None) == matching_grant
            assert await session.scalar(
                sa.text(
                    "SELECT count(*) FROM persistence_outbox WHERE handler='integration_connected_follow_up' "
                    "AND payload->>'request_id'=:id"
                ),
                {"id": card.request_id},
            ) == int(matching_grant)
    finally:
        get_encryption_service.cache_clear()
