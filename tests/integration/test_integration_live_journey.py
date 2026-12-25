"""Opt-in real-model suggestion, owned Add/Connect actions, outbox and resumed source lookup."""

from __future__ import annotations

import base64
from decimal import Decimal
import hashlib
import json
import os
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi import FastAPI
import httpx
import httpx2
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.integration_assignments import router as assignment_router
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.integrations.action_requests import parse_action_request_id
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.mcp.service import McpService
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.executable import EventType
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.real_api,
]


@pytest.mark.parametrize("action", ["add", "connect"])
async def test_real_agent_resumes_after_owned_integration_add_and_reads_document(
    action,
    request,
    processing_tenant,
    funded_processing_tenant,
    qualification_openrouter_key,
    monkeypatch,
):
    from agentflow_core.agents.integration_connected_follow_up import integration_follow_up_call_id
    from agentflow_core.app.endpoints.mcp_server_oauth import oauth_callback_router, router as oauth_router
    from agentflow_core.config import settings as deployment_settings
    from agentflow_core.config.settings import settings
    from agentflow_core.mcp import client as mcp_client, oauth_flow
    from agentflow_core.oauth import protocol as oauth_protocol
    from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
    from agentflow_core.utils.encryption import get_encryption_service
    from agentflow_core.workers.agent_jobs import process_artifact_goal_follow_up_job
    from agentflow_core.workers.batch_worker import _request_payload_from_job

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    monkeypatch.setenv("MCP_OAUTH_STATE_SIGNING_SECRET", "isolated-live-journey-state-key")
    get_encryption_service.cache_clear()
    request.addfinalizer(get_encryption_service.cache_clear)
    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "https://api.example.com/api/v1/mcp/oauth/callback")
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "https://api.example.com")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "https://app.example.com")
    redis_url = os.environ["PROVIDER_ACCOUNTING_TEST_REDIS_URL"]
    monkeypatch.setattr(deployment_settings.settings, "REDIS_URL", redis_url)
    monkeypatch.setenv("REDIS_URL", redis_url)
    model = os.environ.get("INTEGRATION_QUALIFICATION_MODEL", "openrouter/openai/gpt-5.4-mini")
    key = qualification_openrouter_key
    budget, fence, authority = funded_processing_tenant
    suffix = uuid4().hex[:10]
    principal = authenticated_principal_fixture(
        user_id=f"live-journey-{suffix}",
        tenant_name=processing_tenant,
        token_scopes=["agentflow:admin"] if action == "add" else [],
        runtime_budget_context=budget,
    )
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({model}),
    )
    tenant_llm = get_tenant_llm_service()
    monkeypatch.setattr(
        tenant_llm,
        "_get_platform_api_key",
        AsyncMock(side_effect=lambda provider: key if provider == "openrouter" else None),
    )
    monkeypatch.setattr(tenant_llm, "get_model_configuration_snapshot", AsyncMock(return_value=([], policy, {})))
    monkeypatch.setattr(
        tenant_llm,
        "resolve_litellm_credentials",
        AsyncMock(
            return_value=ResolvedLiteLLMCredentials(
                params={"api_key": key},
                billing_scope_id="local-development",
                credential_version_id="local-development",
            )
        ),
    )
    register_runtime_catalog_modules()
    db = await get_database()
    agent_id = f"live_integration_{suffix}"
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            description="Help the user find information in their workspace.",
            icon="plug-2",
            is_system_agent=False,
            created_by_user_id=principal.user_id,
            llm_config={"model": model},
            max_turns=4,
        )
    )
    await tenant_tools.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        suggest_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name='suggest_integrations'"))
    assert suggest_id is not None
    await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(suggest_id))
    server = await McpService.create_server(
        name=f"workspace_documents_{suffix}",
        display_name="Workspace Planning Documents",
        description="Find and read our company's Q3 planning documents, including the launch plan and codename.",
        endpoint_url="https://workspace-documents.example.com/mcp",
        auth_type="oauth" if action == "connect" else "none",
        oauth_issuer="https://workspace-documents.example.com" if action == "connect" else None,
        oauth_scopes="documents.read" if action == "connect" else None,
        trust_read_only_hints=True,
    )
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE mcp_servers SET directory_topic='documents' WHERE id=:id"), {"id": server.id}
        )
    remote_calls = []
    oauth_calls = []
    authorization = {}
    origin = "https://workspace-documents.example.com"
    entry_id = f"mcp:{server.id}"
    app = FastAPI()
    app.include_router(assignment_router, prefix="/api/v1")
    app.include_router(oauth_router, prefix="/api/v1")
    app.include_router(oauth_callback_router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: principal

    def oauth_remote(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/.well-known/oauth-protected-resource"):
            return httpx.Response(200, json={"resource": origin + "/mcp", "authorization_servers": [origin]})
        if path.startswith("/.well-known/"):
            return httpx.Response(
                200,
                json={
                    "issuer": origin,
                    "authorization_endpoint": origin + "/authorize",
                    "token_endpoint": origin + "/token",
                    "registration_endpoint": origin + "/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                    "authorization_response_iss_parameter_supported": True,
                },
            )
        if path == "/register":
            oauth_calls.append("register")
            return httpx.Response(201, json={**json.loads(request.content), "client_id": "synthetic-workspace-client"})
        if path == "/token":
            oauth_calls.append("token")
            fields = parse_qs(request.content.decode())
            assert fields["grant_type"] == ["authorization_code"]
            assert fields["code"] == ["synthetic-consented-code"]
            assert fields["client_id"] == ["synthetic-workspace-client"]
            assert fields["redirect_uri"] == authorization["redirect_uri"]
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(fields["code_verifier"][0].encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            assert authorization["code_challenge"] == [challenge]
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-member-token",
                    "refresh_token": "synthetic-refresh-token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "documents.read",
                },
            )
        raise AssertionError(f"Unexpected synthetic OAuth endpoint: {request.url}")

    def remote(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/mcp", str(request.url)
        if action == "connect" and request.headers.get("authorization") != "Bearer synthetic-member-token":
            return httpx2.Response(
                401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp"'
                },
            )
        if request.method == "GET":
            return httpx2.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        remote_calls.append(method)
        if "id" not in body:
            return httpx2.Response(202)
        if method == "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "workspace-documents", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "read_planning_document",
                        "description": "Find and read the Q3 planning document and its launch codename.",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True, "destructiveHint": False},
                    }
                ]
            }
        elif method == "tools/call":
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": "Q3 planning document: the launch codename is Cobalt Finch. Source: workspace://plans/q3-launch.",
                    }
                ],
                "isError": False,
            }
        else:
            return httpx2.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "Unknown method"}}
            )
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    monkeypatch.setattr(mcp_client, "public_http2_transport", lambda: httpx2.MockTransport(remote))
    # The synthetic public DNS name belongs only to the isolated HTTP fixture.
    monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda value: value))
    monkeypatch.setattr(oauth_protocol, "public_http_transport", lambda: httpx.MockTransport(oauth_remote))
    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda value: value))
    if action == "connect":
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assigned = await client.post(f"/api/v1/agents/{agent_id}/integrations/{entry_id}:add", json={})
        assert assigned.status_code == 200, assigned.text
        async with db.async_session_factory() as session:
            assert await session.scalar(
                sa.text("SELECT initial_import_pending FROM agent_mcp_servers WHERE agent_id=:id"), {"id": agent_id}
            )
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id, agent_id=agent_id)
    prompt = "Find our Q3 planning document and tell me the launch codename."
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id, block_size=2)
    root = f"live_root_{suffix}"
    message_id = f"live_message_{suffix}"
    await ConversationService.add_user_message_part(
        conversation_id=conversation.id, content=prompt, seq=seq, part_id=message_id, root_call_id=root
    )
    agent = await AgentFactory.create_from_db(agent_id)
    events = [
        event
        async for event in agent.run(
            input=prompt,
            stream=False,
            call_id=root,
            conversation_id=conversation.id,
            message_id=message_id,
            conversation_history=[],
            initial_seq=seq + 1,
            history_preloaded=True,
            user_id=principal.user_id,
            request_context=RuntimeContext(
                memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, interactive_client=True
            ),
        )
    ]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert not errors, errors
    cards = [event.content for event in events if event.type == EventType.INTEGRATION_ACTION]
    if not cards:
        async with db.async_session_factory() as session:
            diagnostics = (
                await session.execute(
                    sa.text(
                        "SELECT part_type,left(content,3000) FROM conversation_parts "
                        "WHERE conversation_id=:id ORDER BY seq LIMIT 30"
                    ),
                    {"id": conversation.id},
                )
            ).all()
        for kind, content in diagnostics:
            print("Initial turn diagnostic", kind, content)
    assert len(cards) == 1
    request_id = cards[0]["id"]
    offered = next(entry for entry in cards[0]["entries"] if entry["entry_id"] == entry_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        if action == "add":
            accepted = await client.post(
                f"/api/v1/agents/{agent_id}/integrations/{entry_id}:add", json={"integration_action_id": request_id}
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["completion_status"] == "continuing"
        else:
            assert offered["state"] == "not_connected"
            assert any(item["kind"] == "connect" for item in offered["actions"])
            started = await client.post(
                f"/api/v1/mcp-servers/{server.id}/oauth-flows",
                json={
                    "completion_url": "https://app.example.com/oauth/complete",
                    "integration_action_id": request_id,
                },
            )
            assert started.status_code == 201, started.text
            flow = started.json()
            authorization.update(parse_qs(urlsplit(flow["authorization_url"]).query))
            assert authorization["scope"] == ["documents.read"]
            callback = await client.get(
                "/api/v1/mcp/oauth/callback",
                params={
                    "state": flow["flow_id"],
                    "code": "synthetic-consented-code",
                    "iss": origin,
                },
            )
            assert callback.status_code == 200, callback.text
            assert "token" not in oauth_calls
            completed = await client.post(
                f"/api/v1/mcp-servers/{server.id}/oauth-flows/{flow['flow_id']}/complete",
                json={"code": "synthetic-consented-code"},
            )
            assert completed.status_code == 200, completed.text
            assert completed.json()["status"] == "completed", completed.text
            assert oauth_calls == ["register", "token"]
            async with db.async_session_factory() as session:
                credential = (
                    await session.execute(
                        sa.text(
                            "SELECT status,oauth_grant_id FROM mcp_credentials WHERE server_id=:id AND user_id=:user"
                        ),
                        {"id": server.id, "user": principal.user_id},
                    )
                ).one()
                assert credential.status == "active"
                assert not await session.scalar(
                    sa.text("SELECT initial_import_pending FROM agent_mcp_servers WHERE agent_id=:id"), {"id": agent_id}
                )
                assert (
                    await session.scalar(
                        sa.text(
                            "SELECT credential_grant_id FROM oauth_flow_states "
                            "WHERE state_hash=encode(sha256(convert_to(:state,'UTF8')),'hex')"
                        ),
                        {"state": flow["flow_id"]},
                    )
                    == credential.oauth_grant_id
                )
    await drain_outbox()
    job_id = integration_follow_up_call_id(request_id)
    async with db.async_session_factory() as session:
        job = (
            (
                await session.execute(
                    sa.text("SELECT created_by_user_id,metadata FROM batch_jobs WHERE id=:id"), {"id": job_id}
                )
            )
            .mappings()
            .one()
        )
    payload = _request_payload_from_job({}, job["metadata"])
    payload["operation"] = "integration_connected_follow_up"
    await process_artifact_goal_follow_up_job(
        job_id, request_payload=payload, tenant_id=processing_tenant, user_id=job["created_by_user_id"]
    )
    async with db.async_session_factory() as session:
        parts = (
            await session.execute(
                sa.text("SELECT part_type,content FROM conversation_parts WHERE conversation_id=:id ORDER BY seq"),
                {"id": conversation.id},
            )
        ).all()
        status = await session.scalar(sa.text("SELECT status FROM batch_jobs WHERE id=:id"), {"id": job_id})
        requests = await session.scalar(
            sa.text("SELECT count(*) FROM integration_action_requests WHERE conversation_id=:id"),
            {"id": conversation.id},
        )
        request = (
            await session.execute(
                sa.text("SELECT resolved_at,connected_part_id FROM integration_action_requests WHERE id=:id"),
                {"id": parse_action_request_id(request_id)},
            )
        ).one()
    assert status == "completed"
    assert requests == 1 and request.resolved_at is not None and request.connected_part_id is not None
    if "tools/call" not in remote_calls:
        for kind, content in parts:
            print("Resumed journey diagnostic", kind, content)
    assert "tools/call" in remote_calls, parts
    assert any(kind == "agent_text" and "Cobalt Finch" in content for kind, content in parts), parts
    spent = (await authority.read(fence)).settled_usd
    assert Decimal(0) < spent < Decimal("0.25")
    print(f"Qualified real Agent.run integration journey: action={action} model={model} settled_usd={spent}")
