"""Owned card completion is durable, once-only, and fenced by newer user intent.

Uses real suggestions, directory resolution, assignment, system events and outbox
transactions. A connected card never replays an uncertain tool operation.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.integration_connected_follow_up import (
    _completion_prompt,
    trigger_integration_connected_follow_up,
)
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.integrations.action_completion import (
    IntegrationActionConflict,
    IntegrationActionNotFound,
    complete_integration_action,
    complete_integration_action_in_session,
    stop_integration_action,
)
from agentflow_core.integrations.action_requests import offer_integrations, parse_action_request_id
from agentflow_core.mcp.service import McpService
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.fixture
async def card(processing_tenant):
    db = await get_database()
    suffix = uuid4().hex[:10]
    user_id = canonical_test_user_id(f"integration-card-{suffix}")
    agent_id = f"integration_card_{suffix}"
    now = utc_now_naive()
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            description="Integration card agent",
            icon="test",
            sub_agent_count=0,
            llm_config={"model": "openai/gpt-5.4-mini"},
            created_at=now,
            updated_at=now,
            is_active=True,
            is_system_agent=False,
            created_by_user_id=user_id,
        )
    )
    conversation = await ConversationService.create_conversation(owner_user_id=user_id, agent_id=agent_id)
    principal = set_full_context_fixture(None, processing_tenant, user_id, agent_id=agent_id)
    server = await McpService.create_server(
        name=f"card_{suffix}",
        display_name="Card test service",
        endpoint_url=f"https://card-{suffix}.example.com/mcp",
        auth_type="none",
    )
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id, block_size=1)
    root = f"root_{suffix}"
    await ConversationService.add_user_message_part(
        conversation_id=conversation.id, content="Finish my export", seq=seq, part_id=f"msg_{suffix}", root_call_id=root
    )
    runtime = build_tool_runtime_context(
        call_id=f"call_{suffix}",
        root_call_id=root,
        conversation_id=conversation.id,
        agent_id=agent_id,
        tenant_id=processing_tenant,
        user_id=user_id,
        request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
    )
    entry_id = f"mcp:{server.id}"
    offer = await offer_integrations(
        principal=principal,
        runtime=runtime,
        entry_ids=[entry_id],
        topic="tools",
        trigger="user_asked",
        origin="suggestion",
    )
    assert offer.payload is not None
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("INSERT INTO agent_mcp_servers(agent_id, server_id, archived_at) VALUES (:agent, :server, NULL)"),
            {"agent": agent_id, "server": server.id},
        )
    try:
        yield SimpleNamespace(
            db=db,
            principal=principal,
            request_id=offer.payload["id"],
            entry_id=entry_id,
            conversation_id=conversation.id,
            agent_id=agent_id,
            user_id=user_id,
            root=root,
            tenant=processing_tenant,
        )
    finally:
        clear_context()
        async with tenant_context(processing_tenant):
            async with db.async_session_factory() as session, session.begin():
                await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation.id})
            await McpService.delete_server(server.id)
            await AgentCatalogStore(db).delete_agent(agent_id)


async def _complete(card):
    return await complete_integration_action(
        request_id=card.request_id, entry_id=card.entry_id, principal=card.principal
    )


async def test_completion_is_once_only_and_stop_survives_queued_delivery(card):
    first = await _complete(card)
    second = await _complete(card)
    assert first.status == "continuing" and first.root_call_id
    assert second.status == "already_resolved"
    async with card.db.async_session_factory() as session:
        row = (
            await session.execute(
                sa.text("SELECT * FROM integration_action_requests WHERE id=:id"),
                {"id": parse_action_request_id(card.request_id)},
            )
        ).first()
        assert row.entries[0]["state"] == "ready"
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE id=:id"), {"id": row.connected_part_id}
            )
            == 1
        )
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM persistence_outbox WHERE handler=:handler AND payload->>'request_id'=:id"
                ),
                {"handler": "integration_connected_follow_up", "id": card.request_id},
            )
            == 1
        )
    prompt = await _completion_prompt(conversation_id=card.conversation_id, request_id=card.request_id)
    assert "verify whether it completed" in prompt
    await stop_integration_action(request_id=card.request_id, principal=card.principal)
    assert (
        await trigger_integration_connected_follow_up(conversation_id=card.conversation_id, request_id=card.request_id)
        is None
    )


async def test_newer_user_intent_prevents_automatic_resume(card):
    seq = await conversation_part_store.reserve_conversation_part_seq_block(card.conversation_id, block_size=1)
    await ConversationService.add_user_message_part(
        conversation_id=card.conversation_id,
        content="Never mind",
        seq=seq,
        part_id=f"msg_newer_{uuid4().hex}",
        root_call_id=f"root_newer_{uuid4().hex}",
    )
    result = await _complete(card)
    assert result.status == "resolved" and result.root_call_id is None
    assert await _completion_prompt(conversation_id=card.conversation_id, request_id=card.request_id) is None


async def test_cross_member_and_wrong_agent_cannot_resolve_card(card):
    other = authenticated_principal_fixture(user_id="other-integration-member", tenant_name=card.tenant)
    with pytest.raises(IntegrationActionNotFound):
        await complete_integration_action(request_id=card.request_id, entry_id=card.entry_id, principal=other)
    async with card.db.async_session_factory() as session:
        with pytest.raises(IntegrationActionConflict, match="another agent"):
            async with session.begin():
                await complete_integration_action_in_session(
                    session,
                    request_id=card.request_id,
                    entry_id=card.entry_id,
                    principal=card.principal,
                    expected_agent_id="different_agent",
                )
    assert (await _complete(card)).status == "continuing"


async def test_completion_during_active_turn_waits_then_reloads_new_tool_catalog(card, monkeypatch):
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.agents.goal_background_run_guard import GoalBackgroundRunInFlightError
    from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run, start_conversation_run
    from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
    from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
    from agentflow_core.tools.tool_service import ToolService
    from tests.utils.mock_services import MockLLMService

    async def resolve_model(_tenant_id, model, **_kwargs):
        return ResolvedTenantModel(
            model=model,
            policy=TenantModelPolicy(
                mode="platform", configured_providers=frozenset({"openai"}), allowed_models=frozenset()
            ),
        )

    monkeypatch.setattr("agentflow_core.agents.agent_run.resolve_tenant_model", resolve_model)
    llm = MockLLMService(responses=["The account is connected; I can finish the export."])
    from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules

    register_runtime_catalog_modules()
    await tenant_tools.sync_system_tools_to_db(card.db)
    original_factory = AgentFactory.create_from_db
    old_agent = await original_factory(card.agent_id, llm_service=llm)
    old_names = {tool["function"]["name"] for tool in old_agent.tool_manager.get_openai_tools()}
    tool_name = f"mcp_connected_export_{uuid4().hex[:8]}"
    assert tool_name not in old_names
    tool = await ToolService.create_mcp_tool(
        user_id=card.user_id,
        name=tool_name,
        description="Export the connected account",
        require_approval=False,
        mcp_config={
            "server_id": card.entry_id.removeprefix("mcp:"),
            "remote_tool_name": "export",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": None,
            "tool_digest": "a" * 64,
            "catalog_status": "active",
        },
    )
    await ToolService.set_tool_available(tool.id, True)
    await AgentCatalogStore(card.db).assign_tool_to_agent(card.agent_id, tool.id)
    active_run = await start_conversation_run(
        conversation_id=card.conversation_id,
        message_id=f"msg_active_{uuid4().hex}",
        root_call_id=card.root,
        user_id=card.user_id,
        agent_id=card.agent_id,
        stream=False,
        origin_type="chat",
        execution_kind="foreground",
    )
    assert (await _complete(card)).status == "continuing"
    with pytest.raises(GoalBackgroundRunInFlightError):
        await trigger_integration_connected_follow_up(conversation_id=card.conversation_id, request_id=card.request_id)
    assert not llm.calls_made
    await settle_conversation_run(run_id=active_run, status="completed")

    async def fresh_factory(agent_id, **kwargs):
        return await original_factory(agent_id, llm_service=llm, **kwargs)

    monkeypatch.setattr(AgentFactory, "create_from_db", fresh_factory)
    from agentflow_core.integrations.action_completion import integration_follow_up_call_id
    from agentflow_core.outbox_service import drain_outbox
    from agentflow_core.workers.agent_jobs import process_artifact_goal_follow_up_job
    from agentflow_core.workers.batch_worker import _request_payload_from_job

    await drain_outbox()
    job_id = integration_follow_up_call_id(card.request_id)
    async with card.db.async_session_factory() as session:
        job = (
            await session.execute(
                sa.text("SELECT created_by_user_id, metadata FROM batch_jobs WHERE id=:id"), {"id": job_id}
            )
        ).one()
    payload = _request_payload_from_job({}, job.metadata)
    payload["operation"] = job.metadata["operation"]
    await process_artifact_goal_follow_up_job(
        job_id, request_payload=payload, tenant_id=card.tenant, user_id=job.created_by_user_id
    )
    async with card.db.async_session_factory() as session:
        result = (
            await session.execute(sa.text("SELECT status,error FROM batch_jobs WHERE id=:id"), {"id": job_id})
        ).one()
    assert (result.status, result.error) == ("completed", None)
    assert len(llm.calls_made) == 1
    assert tool_name in {tool["function"]["name"] for tool in llm.calls_made[0]["tools"]}
    assert (
        await trigger_integration_connected_follow_up(conversation_id=card.conversation_id, request_id=card.request_id)
        is None
    )
    assert len(llm.calls_made) == 1


async def test_attention_is_member_and_agent_scoped_with_constant_read_cost(card):
    from sqlalchemy import event

    from agentflow_core.database.migration_models import Agent
    from agentflow_core.integrations.attention import list_integration_attention
    from agentflow_core.integrations.failure_ledger import record_integration_failure
    from agentflow_core.settings.tenant_config_service import set_agent_display_name_override

    await set_agent_display_name_override(card.agent_id, "Export Specialist", updated_by=card.user_id)

    async def read():
        statements = []

        def count(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(card.db.engine.sync_engine, "before_cursor_execute", count)
        try:
            async with card.db.async_session_factory() as session:
                items, has_more = await list_integration_attention(session, principal=card.principal, limit=100)
        finally:
            event.remove(card.db.engine.sync_engine, "before_cursor_execute", count)
        return items, has_more, len(statements)

    async with card.db.async_session_factory() as session, session.begin():
        await record_integration_failure(
            session,
            user_id=card.user_id,
            agent_id=card.agent_id,
            entry_id=card.entry_id,
            reason="transport",
            conversation_id=card.conversation_id,
        )
    assert (await read())[0] == []  # One outage is not the three-within-five-minutes failed state.
    async with card.db.async_session_factory() as session, session.begin():
        for _ in range(2):
            await record_integration_failure(
                session,
                user_id=card.user_id,
                agent_id=card.agent_id,
                entry_id=card.entry_id,
                reason="transport",
                conversation_id=card.conversation_id,
            )
    one, _, cost_one = await read()
    assert len(one) == 1 and one[0]["agent_id"] == card.agent_id
    assert one[0]["agent_display_name"] == "Export Specialist"
    agents = [f"attention_{uuid4().hex}" for _ in range(19)]
    async with card.db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                Agent(id=agent_id, name=agent_id, is_system_agent=False, created_by_user_id=card.user_id)
                for agent_id in agents
            ]
        )
        await session.flush()
        for agent_id in agents:
            await record_integration_failure(
                session,
                user_id=card.user_id,
                agent_id=agent_id,
                entry_id=card.entry_id,
                reason="not_connected",
                conversation_id=card.conversation_id,
            )
        await record_integration_failure(
            session,
            user_id=canonical_test_user_id("another-attention-member"),
            agent_id=card.agent_id,
            entry_id=card.entry_id,
            reason="needs_reauth",
        )
    twenty, has_more, cost_twenty = await read()
    assert len(twenty) == 20 and not has_more
    assert {item["agent_id"] for item in twenty} == {card.agent_id, *agents}
    assert cost_twenty == cost_one == 4
    assert all(item["observed_at"] and item["actions"] for item in twenty)
    async with card.db.async_session_factory() as session, session.begin():
        await session.execute(sa.delete(Agent).where(Agent.id.in_(agents)))


async def test_http_completion_replays_live_root_and_rejects_runtime_sessions(card):
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.connections import router as connections_router
    from agentflow_core.app.endpoints.integration_action_completion import router
    from agentflow_core.app.endpoints.integration_actions import router as integration_actions_router
    from agentflow_core.app.endpoints.mcp_connections import router as mcp_connections_router
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run

    app = FastAPI()
    app.include_router(router)
    app.include_router(connections_router)
    app.include_router(integration_actions_router)
    app.include_router(mcp_connections_router)
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: card.principal
    path = f"/integration-actions/{card.request_id}/entries/{card.entry_id}/complete"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        invalid = await client.post(path, json={"resume": True})
        assert invalid.status_code == 422
        first = await client.post(path, json={})
        assert first.status_code == 200, first.text
        payload = first.json()
        assert payload["status"] == "continuing" and payload["root_call_id"]
        duplicate = await client.post(path, json={})
        assert duplicate.json() == {**payload, "status": "already_resolved"}
        app.dependency_overrides[get_current_user] = lambda: card.principal.model_copy(
            update={"token_use": "runtime_session"}
        )
        assert (await client.post(path, json={})).status_code == 403
        assert (await client.post(f"/integration-actions/{card.request_id}/stop", json={})).status_code == 403
        assert (await client.post(f"/integration-actions/{card.request_id}/dismiss", json={})).status_code == 403
        assert (await client.get(f"/agents/{card.agent_id}/integrations/states")).status_code == 403
        assert (await client.get("/mcp-connections")).status_code == 403
        oauth = await client.post(
            "/connections/oauth-flows",
            json={
                "provider_id": "google_drive",
                "capabilities": ["read"],
                "completion_url": "https://spa.example.com/callback",
                "integration_action_id": card.request_id,
            },
        )
        assert oauth.status_code == 403
        app.dependency_overrides[get_current_user] = lambda: card.principal
        run = await ConversationService.get_run_by_root_call_id(payload["root_call_id"])
        await settle_conversation_run(run_id=run.id, status="completed")
        settled = await client.post(path, json={})
        assert settled.status_code == 200
        assert settled.json() == {
            "status": "already_resolved",
            "conversation_id": card.conversation_id,
            "root_call_id": None,
        }


@pytest.mark.protected_behavior("security-0342")
@pytest.mark.protected_behavior("security-0344")
async def test_member_connect_admission_requires_reachable_assignment(card):
    from fastapi import FastAPI
    import httpx
    from sqlalchemy import event

    from agentflow_core.agents.mcp_user_connections import member_can_connect_server

    server_id = card.entry_id.removeprefix("mcp:")
    statements = []

    def count(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(card.db.engine.sync_engine, "before_cursor_execute", count)
    try:
        assert await member_can_connect_server(server_id, card.principal)
    finally:
        event.remove(card.db.engine.sync_engine, "before_cursor_execute", count)
    assert len(statements) == 1
    await McpService.update_server(server_id, available=False)
    assert not await member_can_connect_server(server_id, card.principal)
    await McpService.update_server(server_id, available=True)
    assert await member_can_connect_server(server_id, card.principal)
    async with card.db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE agent_mcp_servers SET archived_at = now() WHERE agent_id=:id"), {"id": card.agent_id}
        )
    assert not await member_can_connect_server(server_id, card.principal)
    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints import mcp_server_oauth
    from agentflow_core.app.middleware.auth import get_current_user

    oauth_server = await McpService.create_server(
        name=f"unassigned_oauth_{uuid4().hex[:8]}",
        display_name="Unassigned OAuth service",
        endpoint_url="https://unassigned.example.com/mcp",
        auth_type="oauth",
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(mcp_server_oauth.router)
    app.dependency_overrides[get_current_user] = lambda: card.principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.post(
            f"/mcp-servers/{oauth_server.id}/oauth-flows",
            json={
                "completion_url": "https://app.example.com/mcp/oauth/complete",
                "integration_action_id": card.request_id,
            },
        )
    assert denied.status_code == 403, denied.text


@pytest.mark.protected_behavior("security-0346")
@pytest.mark.parametrize("interactive", [True, False], ids=["chat-card", "unattended-attention-only"])
async def test_real_mcp_auth_failure_persists_owned_action_or_attention(card, interactive, monkeypatch):
    from agentflow_core.agents.conversation_memory import ConversationMemoryManager
    from agentflow_core.agents.mcp_user_connections import member_can_connect_server
    from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
    from agentflow_core.agents.tool_executor import ToolExecutor
    from agentflow_core.bundled.connection_providers.notion.provider import PROVIDER
    from agentflow_core.integrations.states import resolve_integration_states
    from agentflow_core.mcp_contract import McpToolConfiguration
    from agentflow_core.models.executable import EventType, ExecutionContext, reserve_owned_seq_block
    from agentflow_core.provider_catalog.directory import get_integration_directory, record_catalog_install
    from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
    from agentflow_core.tools.mcp_runtime import McpTool
    from agentflow_core.tools.tool_manager import ToolManager
    from agentflow_core.utils.async_tasks import drain_background_tasks
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setitem(CONNECTION_PROVIDERS, "notion", PROVIDER)
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    server = await McpService.create_server(
        name=f"auth_failure_{uuid4().hex[:8]}",
        display_name="Notion MCP",
        endpoint_url="https://mcp.notion.com/mcp",
        auth_type="oauth",
    )
    async with card.db.async_session_factory() as session, session.begin():
        await record_catalog_install(server_id=server.id, catalog_id="notion", session=session)
        await session.execute(
            sa.text("INSERT INTO agent_mcp_servers(agent_id, server_id, archived_at) VALUES (:agent,:server,NULL)"),
            {"agent": card.agent_id, "server": server.id},
        )
    entry_id = "mcp:notion"
    async with card.db.async_session_factory() as session:
        model_ids = {entry.entry_id for entry in await get_integration_directory(session)}
        preflight = await resolve_integration_states(session, principal=card.principal, agent_id=card.agent_id)
    assert "connection:notion" in model_ids and entry_id not in model_ids
    state = next(state for state in preflight if state.entry_id == entry_id)
    assert state.state == "not_connected"
    assert [action.kind for action in state.actions] == ["connect"]
    assert await member_can_connect_server(server.id, card.principal)
    from agentflow_core.bundled.tools.internal.suggest_integrations import suggest_integrations
    from agentflow_core.exceptions import ToolError

    with pytest.raises(ToolError) as hidden:
        [
            event
            async for event in suggest_integrations(
                entry_ids=[entry_id],
                topic="documents",
                trigger="user_asked",
                runtime=build_tool_runtime_context(
                    call_id="hidden-suggestion",
                    root_call_id="hidden-suggestion",
                    conversation_id=card.conversation_id,
                    agent_id=card.agent_id,
                    tenant_id=card.tenant,
                    user_id=card.user_id,
                    request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
                ),
            )
        ]
    assert hidden.value.error_type == "VALIDATION_ERROR"
    tool = McpTool(
        name="mcp_auth_card_test",
        description="Read the connected account",
        require_approval=False,
        mcp_config=McpToolConfiguration(
            server_id=server.id,
            remote_tool_name="read",
            input_schema={"type": "object"},
            output_schema=None,
            tool_digest="a" * 64,
            catalog_status="active",
        ),
    )
    manager = ToolManager("AuthCard")
    manager.register_tool(tool)
    root = f"auth_failure_root_{uuid4().hex}"
    seq_start, seq_end = await reserve_owned_seq_block(card.conversation_id)
    context = ExecutionContext(
        initial_seq=seq_start,
        seq_block_end=seq_end,
        call_id=root,
        root_call_id=root,
        conversation_id=card.conversation_id,
        tenant_id=card.tenant,
        user_id=card.user_id,
        conversation_history=[],
        verbose=False,
    )
    context.active_model = "openai/gpt-5.4-mini"
    try:
        async with standalone_conversation_writer(
            conversation_id=card.conversation_id,
            call_id=root,
            parent_call_id=None,
            user_id=card.user_id,
            message_id=None,
            agent_id=card.agent_id,
        ):
            with bind_response_root(root):
                executor = ToolExecutor(
                    tool_manager=manager, memory_manager=ConversationMemoryManager(), agent_name="AuthCard"
                )
                events = [
                    event
                    async for event in executor.execute(
                        context=context,
                        tool_calls=[
                            {
                                "id": f"auth_call_{uuid4().hex}",
                                "type": "function",
                                "function": {"name": tool.name, "arguments": "{}"},
                            }
                        ],
                        request_context=RuntimeContext(
                            memory_enabled=False, interactive_client=interactive, automated=not interactive
                        ),
                    )
                ]
        actions = [event.content for event in events if event.type == EventType.INTEGRATION_ACTION]
        async with card.db.async_session_factory() as session:
            failures = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT reason FROM integration_failure_ledger "
                            "WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
                        ),
                        {"user": card.user_id, "agent": card.agent_id, "entry": entry_id},
                    )
                )
                .scalars()
                .all()
            )
        assert failures == ["not_connected"]
        if interactive:
            assert len(actions) == 1
            serialized_actions = json.dumps(actions)
            assert tool.name not in serialized_actions
            assert "inputSchema" not in serialized_actions and "input_schema" not in serialized_actions
            assert actions[0]["entries"][0]["entry_id"] == entry_id
            assert actions[0]["entries"][0]["state"] == "not_connected"
            from fastapi import FastAPI
            import httpx

            from agentflow_core.app.api_errors import ApiError, api_error_handler
            from agentflow_core.app.endpoints.integration_action_completion import router as completion_router
            from agentflow_core.app.endpoints.integration_actions import router as states_router
            from agentflow_core.app.endpoints.integration_assignments import router as assignment_router
            from agentflow_core.app.middleware.auth import get_current_user
            from agentflow_core.integrations.action_completion import bind_integration_action_flow

            request_id = actions[0]["id"]
            foreign = authenticated_principal_fixture(
                user_id=canonical_test_user_id("foreign-notion-member"), tenant_name=card.tenant
            )
            with pytest.raises(IntegrationActionNotFound):
                await bind_integration_action_flow(
                    request_id=request_id,
                    entry_id=entry_id,
                    server_id=server.id,
                    flow_id="foreign-flow",
                    principal=foreign,
                )
            await bind_integration_action_flow(
                request_id=request_id,
                entry_id=entry_id,
                server_id=server.id,
                flow_id="owned-notion-flow",
                principal=card.principal,
            )
            from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules

            register_runtime_catalog_modules()
            await tenant_tools.sync_system_tools_to_db(card.db)
            app = FastAPI()
            app.add_exception_handler(ApiError, api_error_handler)
            app.include_router(states_router)
            app.include_router(completion_router)
            app.include_router(assignment_router)
            app.dependency_overrides[get_current_user] = lambda: card.principal
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                refreshed = await client.get(
                    f"/agents/{card.agent_id}/integrations/states", params={"entry_ids": entry_id}
                )
                assert refreshed.status_code == 200, refreshed.text
                assert refreshed.json()["entries"][0]["state"] == "not_connected"
                path = f"/integration-actions/{request_id}/entries/{entry_id}/complete"
                assert (await client.post(path, json={})).status_code == 409
                added = await client.post(f"/agents/{card.agent_id}/integrations/{entry_id}:add", json={})
                assert added.status_code == 200, added.text
                assert added.json()["server_id"] == server.id
                await McpService.upsert_credential(
                    server_id=server.id,
                    credential_scope="user",
                    user_id=card.user_id,
                    auth_type="oauth",
                    payload={"tokens": {"access_token": "local-test-token", "token_type": "Bearer"}},
                )
                from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult

                discovered = McpDiscoveryResult(
                    "notion",
                    "1",
                    "2025-11-25",
                    [DiscoveredMcpTool("read", "Read", "Read", {"type": "object"}, None, "a" * 64)],
                    "b" * 64,
                )
                current = await McpService.get_server(server.id)
                await McpService.update_server_catalog(server.id, discovery=discovered, expected_server=current)
                await McpService.import_catalog_tools(
                    server=await McpService.get_server(server.id), created_by_user_id=card.user_id
                )
                app.dependency_overrides[get_current_user] = lambda: foreign
                assert (await client.post(path, json={})).status_code == 404
                app.dependency_overrides[get_current_user] = lambda: card.principal
                completed = await client.post(path, json={})
                assert completed.status_code == 200, completed.text
                assert completed.json()["status"] == "continuing"
        else:
            from agentflow_core.integrations.attention import list_integration_attention

            assert actions == []
            async with card.db.async_session_factory() as session:
                attention, _ = await list_integration_attention(session, principal=card.principal, limit=100)
            item = next(item for item in attention if item["entry_id"] == entry_id)
            assert item["agent_id"] == card.agent_id
            assert [action["kind"] for action in item["actions"]] == ["connect"]
    finally:
        await drain_background_tasks()
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


async def test_deleted_server_leaves_owned_card_pending_with_a_conflict(card):
    await McpService.delete_server(card.entry_id.removeprefix("mcp:"))
    with pytest.raises(IntegrationActionConflict, match="no longer available"):
        await _complete(card)
    async with card.db.async_session_factory() as session:
        resolved = await session.scalar(
            sa.text("SELECT resolved_at FROM integration_action_requests WHERE id=:id"),
            {"id": parse_action_request_id(card.request_id)},
        )
    assert resolved is None
