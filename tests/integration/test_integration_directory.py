"""Integration suggestions across real catalogs, grants, SQL state and prompt caches."""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import event

from agentflow_core import conversation_part_store
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import clear_context, set_tools
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.integrations.action_requests import (
    dismiss_integration_action,
    offer_integrations,
    parse_action_request_id,
)
from agentflow_core.integrations.failure_ledger import record_integration_failure, record_integration_success
from agentflow_core.integrations.states import resolve_integration_states
from agentflow_core.mcp.service import McpService
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts.block_registry import PromptBlockRegistry, prompt_block_registry
from agentflow_core.provider_catalog.directory import get_integration_directory, record_catalog_install
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest_asyncio.fixture
async def directory_world(processing_tenant, monkeypatch):
    from agentflow_core.database.connection import set_current_tenant
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    from agentflow_core.tools.discovery import import_tool_modules

    import_tool_modules(raise_on_failure=True)
    providers = dict(CONNECTION_PROVIDERS)
    code_tools = dict(tool_registry._tools_by_name)
    modules = set(sys.modules)
    CONNECTION_PROVIDERS.clear()
    provider_tool_names = []
    for name in ("google_drive", "notion"):
        manifest = importlib.import_module(f"connection_providers.{name}.provider").PROVIDER
        CONNECTION_PROVIDERS[name] = manifest
        module = importlib.import_module(f"connection_providers.{name}.tools")
        for binding in manifest.tool_bindings:
            provider_tool_names.append(binding.tool_name)
            tool_registry.register_tool(getattr(module, binding.tool_name).get())
    principal = authenticated_principal_fixture(
        user_id=RealTestDataFactory.create_unique_id("directory-member"), tenant_name=processing_tenant
    )
    agent_id = RealTestDataFactory.create_unique_id("directory-agent")
    db = await get_database()
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            description="Directory contract agent",
            icon="plug-2",
            is_system_agent=False,
            created_by_user_id=principal.user_id,
            llm_config={},
        )
    )
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id, agent_id=agent_id)
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id, block_size=1)
    await ConversationService.add_user_message_part(
        conversation_id=conversation.id,
        content="Find our Q3 planning doc",
        seq=seq,
        part_id=RealTestDataFactory.create_unique_id("message"),
        root_call_id="original-root",
    )
    clear_context()
    set_current_tenant(processing_tenant)
    set_full_context_fixture(None, processing_tenant, principal.user_id, agent_id=agent_id, auth_principal=principal)
    set_tools(["suggest_integrations"])
    try:
        yield SimpleNamespace(
            principal=principal,
            agent_id=agent_id,
            conversation_id=conversation.id,
            tenant=processing_tenant,
            user_seq=seq,
        )
    finally:
        clear_context()
        get_encryption_service.cache_clear()
        CONNECTION_PROVIDERS.clear()
        CONNECTION_PROVIDERS.update(providers)
        for name in provider_tool_names:
            if name in code_tools:
                tool_registry._tools_by_name[name] = code_tools[name]
            else:
                tool_registry._tools_by_name.pop(name, None)
        tool_registry._tools_by_id.clear()
        tool_registry._tools_by_id.update({tool.id: tool for tool in tool_registry._tools_by_name.values()})
        for name in set(sys.modules) - modules:
            if name.startswith(
                ("connection_providers.", "agentflow_core.bundled.connection_providers.")
            ) and name.endswith(".tools"):
                sys.modules.pop(name)


def runtime(directory_world, *, turn="offer-root", automated=False, interactive_client=True, goal_unattended=False):
    return build_tool_runtime_context(
        call_id=turn + "-call",
        root_call_id=turn,
        conversation_id=directory_world.conversation_id,
        agent_id=directory_world.agent_id,
        tenant_id=directory_world.tenant,
        user_id=directory_world.principal.user_id,
        request_context=RuntimeContext(
            memory_enabled=True,
            interactive_client=interactive_client and not automated,
            automated=automated,
            goal_unattended=goal_unattended,
        ),
    )


async def server(directory_world, *, auth="none", assigned=False, name=None, endpoint=None):
    suffix = uuid.uuid4().hex[:10]
    result = await McpService.create_server(
        name=name if name is not None else "directory_" + suffix,
        display_name="Directory " + suffix,
        description="Search internal reference documents",
        auth_type=auth,
        endpoint_url=endpoint if endpoint is not None else f"https://directory-{suffix}.example.com/mcp",
    )
    if assigned:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                sa.text("INSERT INTO agent_mcp_servers(agent_id,server_id) VALUES(:agent,:server)"),
                {"agent": directory_world.agent_id, "server": result.id},
            )
            await session.commit()
    return result


async def test_directory_deduplicates_explicit_services_and_preserves_custom_servers(directory_world):
    notion = await server(directory_world, auth="oauth", name="notion", endpoint="https://mcp.notion.com/mcp")
    async with (await get_database()).async_session_factory() as session:
        await record_catalog_install(server_id=notion.id, catalog_id="notion", session=session)
        await session.commit()
    custom = await server(directory_world)
    db = await get_database()
    statements = []

    def count(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", count)
    try:
        async with db.async_session_factory() as session:
            directory = await get_integration_directory(session)
            assert len(statements) == 1
            actual = await get_integration_directory(session, include_installed_alternatives=True)
            assert len(statements) == 2
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", count)
    ids = [entry.entry_id for entry in directory]
    assert next(entry for entry in actual if entry.entry_id == "mcp:notion").server_id == notion.id
    assert "connection:notion" in ids and "mcp:notion" not in ids
    assert "connection:google_drive" in ids and "connection:github" not in ids
    drive = next(entry for entry in directory if entry.entry_id == "connection:google_drive")
    assert drive.to_wire()["capability_labels"] == {"drive.files.read": "Find and read files you select"}
    assert f"mcp:{custom.id}" in ids and "mcp:linear" in ids
    assert [(entry.topic, entry.display_name.casefold(), entry.entry_id) for entry in directory] == sorted(
        (entry.topic, entry.display_name.casefold(), entry.entry_id) for entry in directory
    )
    assert next(entry for entry in directory if entry.entry_id == "mcp:linear").server_id is None

    await McpService.delete_server(notion.id)
    async with (await get_database()).async_session_factory() as session:
        actual = await get_integration_directory(session, include_installed_alternatives=True)
    assert "mcp:notion" not in {entry.entry_id for entry in actual}


@pytest.mark.parametrize("role", ["member", "owner", "admin"])
@pytest.mark.parametrize(
    "state",
    [
        "ready",
        "not_connected",
        "needs_reauth",
        "missing_capabilities",
        "connecting",
        "failed",
        "not_on_agent",
        "not_installed",
    ],
)
async def test_states_and_actions_use_current_grants_and_caller_role(directory_world, role, state):
    principal = (
        directory_world.principal
        if role == "owner"
        else authenticated_principal_fixture(
            user_id="other-" + uuid.uuid4().hex,
            tenant_name=directory_world.tenant,
            token_scopes=["agentflow:admin"] if role == "admin" else [],
        )
    )
    if state == "not_installed":
        entry_id = "mcp:linear"
    else:
        item = await server(directory_world, auth="oauth", assigned=state != "not_on_agent")
        entry_id = f"mcp:{item.id}"
        if state not in {"not_on_agent", "not_connected"}:
            credential = await McpService.upsert_credential(
                server_id=item.id,
                credential_scope="user",
                user_id=principal.user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "fixture-access", "token_type": "Bearer"}},
                status="active",
                background_safe=False,
                refreshable=False,
            )
            async with (await get_database()).async_session_factory() as session:
                if state in {"needs_reauth", "connecting"}:
                    await session.execute(
                        sa.text("UPDATE mcp_credentials SET status=:status WHERE id=:id"),
                        {
                            "status": "pending_projection" if state == "connecting" else "needs_reauth",
                            "id": credential.id,
                        },
                    )
                elif state == "missing_capabilities":
                    await record_integration_failure(
                        session,
                        user_id=principal.user_id,
                        agent_id=directory_world.agent_id,
                        entry_id=entry_id,
                        reason="missing_capabilities",
                        missing_capabilities=("write",),
                    )
                elif state == "failed":
                    for _ in range(3):
                        await record_integration_failure(
                            session,
                            user_id=principal.user_id,
                            agent_id=directory_world.agent_id,
                            entry_id=entry_id,
                            reason="transport",
                        )
                await session.commit()
    async with (await get_database()).async_session_factory() as session:
        states = await resolve_integration_states(
            session, principal=principal, agent_id=directory_world.agent_id, entry_ids=[entry_id]
        )
    assert len(states) == 1
    actual = states[0]
    assert actual.state == state
    expected = {
        "ready": [],
        "not_connected": ["connect"],
        "needs_reauth": ["reconnect"],
        "missing_capabilities": ["grant_access"],
        "connecting": [],
        "failed": ["retry"],
        "not_on_agent": ["request_access" if role == "member" else "add_to_agent"],
        "not_installed": ["set_up" if role == "admin" else "request_access"],
    }[state]
    assert [action.kind for action in actual.actions] == expected
    if state == "missing_capabilities":
        assert actual.missing_capabilities == ("write",)


async def test_state_query_count_is_constant_for_one_and_twenty_servers(directory_world):
    items = [await server(directory_world, assigned=True) for _ in range(20)]
    counts = []
    database = await get_database()
    for selected in (items[:1], items):
        statements = []

        def count(_conn, _cursor, statement, *_args, counted=statements):
            counted.append(statement)

        async with database.async_session_factory() as session:
            event.listen(database.engine.sync_engine, "before_cursor_execute", count)
            try:
                states = await resolve_integration_states(
                    session,
                    principal=directory_world.principal,
                    agent_id=directory_world.agent_id,
                    entry_ids=[f"mcp:{item.id}" for item in selected],
                )
            finally:
                event.remove(database.engine.sync_engine, "before_cursor_execute", count)
        assert [state.state for state in states] == ["ready"] * len(selected)
        counts.append(len(statements))
    assert counts == [6, 6]


async def test_offer_is_durable_deduplicated_and_unauthorized_dismissal_cannot_change_it(directory_world):
    first = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world),
        entry_ids=["mcp:linear"],
        topic="issues",
        trigger="user_asked",
        origin="suggestion",
    )
    assert first.result["status"] == "offered"
    assert first.payload["entries"][0]["actions"][0]["kind"] == "request_access"
    action_id = first.payload["id"]
    other = authenticated_principal_fixture(user_id="other", tenant_name=directory_world.tenant)
    async with (await get_database()).async_session_factory() as session:
        assert not await dismiss_integration_action(session, request_id=action_id, principal=other)
        row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT entries,original_user_seq,action_context,dismissed_at "
                        "FROM integration_action_requests WHERE id=:id"
                    ),
                    {"id": parse_action_request_id(action_id)},
                )
            )
            .mappings()
            .one()
        )
        assert row["entries"][0]["entry_id"] == "mcp:linear"
        assert row["original_user_seq"] == directory_world.user_seq and row["dismissed_at"] is None
        assert row["action_context"]["budget_context"] == directory_world.principal.runtime_budget_context.model_dump(
            mode="json", by_alias=True
        )
        assert await dismiss_integration_action(session, request_id=action_id, principal=directory_world.principal)
        await session.commit()
    repeated = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world, turn="later-root"),
        entry_ids=["mcp:linear"],
        topic="issues",
        trigger="user_asked",
        origin="suggestion",
    )
    assert repeated.payload is None and repeated.result["status"] == "already_offered"


@pytest.mark.protected_behavior("security-0343")
@pytest.mark.parametrize("unattended", ["no_interactive_client", "automated", "goal_unattended"])
async def test_proactive_limit_and_unattended_gate_persist_no_extra_card(directory_world, unattended):
    first = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world),
        entry_ids=["mcp:linear"],
        topic="issues",
        trigger="proactive",
        origin="suggestion",
    )
    assert first.result["status"] == "offered"
    second = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world, turn="new-root"),
        entry_ids=["mcp:figma"],
        topic="designs",
        trigger="proactive",
        origin="suggestion",
    )
    assert second.payload is None and second.result["status"] == "rate_limited"
    with pytest.raises(ToolError) as rejected:
        await offer_integrations(
            principal=directory_world.principal,
            runtime=runtime(
                directory_world,
                turn="scheduled-root",
                interactive_client=unattended != "no_interactive_client",
                automated=unattended == "automated",
                goal_unattended=unattended == "goal_unattended",
            ),
            entry_ids=["mcp:linear"],
            topic="issues",
            trigger="user_asked",
            origin="suggestion",
        )
    assert rejected.value.error_type == "INTEGRATION_SUGGESTION_UNAVAILABLE"
    async with (await get_database()).async_session_factory() as session:
        assert (
            await session.execute(
                sa.text("SELECT count(*) FROM integration_action_requests WHERE conversation_id=:id"),
                {"id": directory_world.conversation_id},
            )
        ).scalar_one() == 1


@pytest.mark.parametrize("eligible_first", [False, True])
async def test_prompt_cache_separates_agents_and_per_run_tool_eligibility(directory_world, eligible_first):
    registration = prompt_block_registry.get_block("integration_directory")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)
    order = [eligible_first, not eligible_first, eligible_first]
    for enabled in order:
        set_tools(["suggest_integrations"] if enabled else [])
        blocks = await registry.build_blocks(
            "agent-with-suggestions" if enabled else "agent-without-suggestions",
            names=["integration_directory"],
            raise_on_error=True,
        )
        assert bool(blocks) == enabled
        if enabled:
            assert "connection:google_drive" in blocks["integration_directory"]
    set_tools([])
    assert (
        await registry.build_blocks("agent-with-suggestions", names=["integration_directory"], raise_on_error=True)
        == {}
    )


async def test_successful_read_does_not_clear_write_scope_step_up(directory_world):
    item = await server(directory_world, assigned=True)
    entry_id = f"mcp:{item.id}"
    async with (await get_database()).async_session_factory() as session:
        await record_integration_failure(
            session,
            user_id=directory_world.principal.user_id,
            agent_id=directory_world.agent_id,
            entry_id=entry_id,
            reason="missing_capabilities",
            missing_capabilities=("write",),
        )
        await record_integration_success(
            session, user_id=directory_world.principal.user_id, agent_id=directory_world.agent_id, entry_id=entry_id
        )
        assert (
            await session.execute(
                sa.text(
                    "SELECT missing_capabilities,consecutive_failures "
                    "FROM integration_failure_ledger WHERE entry_id=:id"
                ),
                {"id": entry_id},
            )
        ).one() == (["write"], 0)
        await record_integration_success(
            session,
            user_id=directory_world.principal.user_id,
            agent_id=directory_world.agent_id,
            entry_id=entry_id,
            auth_succeeded=True,
            granted_capabilities=("write",),
        )
        assert (
            await session.execute(
                sa.text("SELECT count(*) FROM integration_failure_ledger WHERE entry_id=:id"), {"id": entry_id}
            )
        ).scalar_one() == 0


async def test_failure_evidence_isolated_by_member_and_agent(directory_world):
    item = await server(directory_world, assigned=True)
    entry_id = f"mcp:{item.id}"
    async with (await get_database()).async_session_factory() as session:
        await record_integration_failure(
            session,
            user_id=directory_world.principal.user_id,
            agent_id=directory_world.agent_id,
            entry_id=entry_id,
            reason="needs_reauth",
        )
        for _ in range(3):
            await record_integration_failure(
                session,
                user_id="another-member",
                agent_id=directory_world.agent_id,
                entry_id=entry_id,
                reason="transport",
            )
        await record_integration_failure(
            session,
            user_id=directory_world.principal.user_id,
            agent_id="another-agent",
            entry_id=entry_id,
            reason="missing_capabilities",
            missing_capabilities=("write",),
        )
        await session.commit()
        rows = (
            await session.execute(
                sa.text(
                    "SELECT user_id,agent_id,reason,consecutive_failures FROM integration_failure_ledger "
                    "WHERE entry_id=:id ORDER BY user_id,agent_id"
                ),
                {"id": entry_id},
            )
        ).all()
        assert len(rows) == 3
        assert ("another-member", directory_world.agent_id, "transport", 3) in rows
        assert (directory_world.principal.user_id, directory_world.agent_id, "needs_reauth", 0) in rows
        assert (directory_world.principal.user_id, "another-agent", "missing_capabilities", 0) in rows
        await record_integration_success(
            session,
            user_id=directory_world.principal.user_id,
            entry_id=entry_id,
            auth_succeeded=True,
            granted_capabilities=("read",),
        )
        rows = (
            await session.execute(
                sa.text("SELECT user_id,agent_id,reason FROM integration_failure_ledger WHERE entry_id=:id"),
                {"id": entry_id},
            )
        ).all()
        assert set(rows) == {
            ("another-member", directory_world.agent_id, "transport"),
            (directory_world.principal.user_id, "another-agent", "missing_capabilities"),
        }


async def test_member_http_states_and_dismiss_contract(directory_world):
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.endpoints.integration_actions import router
    from agentflow_core.app.middleware.auth import get_current_user

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: directory_world.principal
    offer = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world),
        entry_ids=["mcp:linear"],
        topic="issues",
        trigger="user_asked",
        origin="suggestion",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        states = await client.get(
            f"/api/v1/agents/{directory_world.agent_id}/integrations/states", params={"entry_ids": "mcp:linear"}
        )
        assert states.status_code == 200, states.text
        (entry,) = states.json()["entries"]
        assert entry["state"] == "not_installed"
        assert entry["entry_id"] == "mcp:linear"
        assert entry["capability_labels"] == {}
        assert {key: entry[key] for key in ("server_id", "provider_id", "account_label")} == {
            "server_id": None,
            "provider_id": None,
            "account_label": None,
        }
        assert "logo_url" in entry
        assert entry["topic"] == "issues"
        assert entry["actions"] == [
            {
                "kind": "request_access",
                "label": "Ask an admin",
                "href": f"/agent-configuration/agents?agent={directory_world.agent_id}",
            }
        ]
        invalid = await client.post(
            f"/api/v1/integration-actions/{offer.payload['id']}/dismiss", json={"unexpected": True}
        )
        assert invalid.status_code == 422
        dismissed = await client.post(f"/api/v1/integration-actions/{offer.payload['id']}/dismiss", json={})
        assert dismissed.status_code == 200 and dismissed.json() == {"dismissed": True}


@pytest.mark.real_api
@pytest.mark.parametrize(
    "prompt,topic",
    [
        ("Find our Q3 planning document", "documents"),
        ("What issues shipped last sprint?", "issues"),
    ],
)
async def test_live_model_indirect_need_dispatches_durable_card(
    directory_world, funded_processing_tenant, qualification_openrouter_key, monkeypatch, prompt, topic
):
    """Opt-in provider choice + real tool dispatch + PostgreSQL persistence, without a forced tool choice."""
    import json
    from unittest.mock import AsyncMock

    from agentflow_core.bundled.tools.internal.suggest_integrations import suggest_integrations
    from agentflow_core.context.tool_context import current_auth_principal
    from agentflow_core.llm.litellm_service import LiteLLMService
    from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
    from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
    from agentflow_core.models.executable import EventType
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

    key = qualification_openrouter_key
    budget, _, _ = funded_processing_tenant
    principal = authenticated_principal_fixture(
        user_id=directory_world.principal.user_id,
        tenant_name=directory_world.tenant,
        runtime_budget_context=budget,
    )
    model = os.environ.get("INTEGRATION_QUALIFICATION_MODEL", "openrouter/openai/gpt-5.4-mini")
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({model}),
    )
    tenant_llm = get_tenant_llm_service()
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
    token = current_auth_principal.set(principal)
    try:
        registration = prompt_block_registry.get_block("integration_directory")
        registry = PromptBlockRegistry()
        registry._register(registration)
        blocks = await registry.build_blocks(
            directory_world.agent_id, names=["integration_directory"], raise_on_error=True
        )
        tool = suggest_integrations.get()
        messages = [
            {
                "role": "system",
                "content": "Help the user. You currently have no connected document or issue tools.\n"
                + blocks["integration_directory"],
            },
            {"role": "user", "content": prompt},
        ]
        response = await LiteLLMService(request_timeout=60).create_chat_completion(
            messages=messages,
            model=model,
            stream=False,
            tools=[tool.get_tool_definition()],
            tool_choice="auto",
            max_tokens=600,
            tenant_id=directory_world.tenant,
        )
        calls = response.choices[0].message.tool_calls
        assert calls is not None and len(calls) == 1
        call = calls[0]
        assert call.function.name == "suggest_integrations"
        args = json.loads(call.function.arguments)

        async def dispatch(turn):
            return [event async for event in tool.run(args, stream=False, runtime=runtime(directory_world, turn=turn))]

        first = await dispatch("live-root")
        cards = [event for event in first if event.type == EventType.INTEGRATION_ACTION]
        assert len(cards) == 1
        assert all(entry["topic"] == topic for entry in cards[0].content["entries"])
        repeated = await dispatch("repeat-root")
        assert not any(event.type == EventType.INTEGRATION_ACTION for event in repeated)
        async with (await get_database()).async_session_factory() as session:
            count = (
                await session.execute(
                    sa.text("SELECT count(*) FROM integration_action_requests WHERE conversation_id=:id"),
                    {"id": directory_world.conversation_id},
                )
            ).scalar_one()
        assert count == 1
    finally:
        current_auth_principal.reset(token)


async def test_explicit_oauth_configuration_fails_before_startup_when_incomplete(directory_world, monkeypatch):
    from agentflow_core.bootstrap import startup
    from agentflow_core.config import settings as deployment_settings
    from agentflow_core.config.settings import settings

    monkeypatch.setattr(startup, "AGENTFLOW_ALLOW_NO_DATABASE", False)
    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "https://api.example.com/api/v1/mcp/oauth/callback")
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "")
    monkeypatch.setattr(deployment_settings.settings, "WEB_BASE_URL", None)
    with pytest.raises(ValueError, match="MCP_OAUTH_COMPLETION_ORIGINS"):
        await startup.Application().startup()


async def test_installed_oauth_tenant_cannot_become_ready_without_oauth_configuration(directory_world, monkeypatch):
    from agentflow_core.bootstrap.startup import Application
    from agentflow_core.config import settings as deployment_settings
    from agentflow_core.config.settings import settings

    await server(directory_world, auth="oauth")
    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "")
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", None)
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "")
    monkeypatch.setattr(deployment_settings.settings, "WEB_BASE_URL", None)
    application = Application()
    await application._prewarm_tenant(directory_world.tenant)
    readiness = application.startup_tenant_readiness()[directory_world.tenant]
    assert readiness["status"] == "failed"
    assert "MCP_OAUTH_PUBLIC_CALLBACK_URL" in readiness["reason"]


async def test_oauth_configuration_derives_tenant_urls_and_rejects_invalid_explicit_origin(
    directory_world, monkeypatch
):
    from agentflow_core.config import settings as deployment_settings
    from agentflow_core.config.settings import settings
    from agentflow_core.mcp.oauth_config import oauth_callback_url, oauth_completion_origins

    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "")
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "")
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", "https://api.example.com")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "")
    monkeypatch.setattr(deployment_settings.settings, "WEB_BASE_URL", "https://{tenant}.example.com")
    assert oauth_callback_url() == "https://api.example.com/api/v1/mcp/oauth/callback"
    assert oauth_completion_origins(tenant_id=directory_world.tenant) == f"https://{directory_world.tenant}.example.com"
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "not-an-origin")
    with pytest.raises(ValueError):
        oauth_completion_origins(tenant_id=directory_world.tenant)


async def test_custom_topic_update_invalidates_rendered_directory_after_commit(directory_world, monkeypatch):
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.integration_actions import router
    from agentflow_core.app.endpoints.mcp_servers import router as mcp_router
    from agentflow_core.app.middleware.auth import get_current_user

    item = await server(directory_world)
    installed = await server(directory_world, name="linear", endpoint="https://mcp.linear.app/mcp")
    async with (await get_database()).async_session_factory() as session:
        await record_catalog_install(server_id=installed.id, catalog_id="linear", session=session)
        await session.commit()
    before = await prompt_block_registry.build_blocks(
        directory_world.agent_id, names=["integration_directory"], raise_on_error=True
    )
    assert f"mcp:{item.id} | {item.display_name} | tools |" in before["integration_directory"]
    admin = authenticated_principal_fixture(
        user_id=directory_world.principal.user_id, tenant_name=directory_world.tenant, token_scopes=["agentflow:admin"]
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.include_router(mcp_router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        changed = await client.patch(f"/api/v1/mcp-servers/{item.id}/directory", json={"topic": "designs"})
        assert changed.status_code == 200, changed.text
        curated = await client.patch(f"/api/v1/mcp-servers/{installed.id}/directory", json={"topic": "designs"})
        assert curated.status_code == 422
    after = await prompt_block_registry.build_blocks(
        directory_world.agent_id, names=["integration_directory"], raise_on_error=True
    )
    assert f"mcp:{item.id} | {item.display_name} | designs |" in after["integration_directory"]
    async with (await get_database()).async_session_factory() as session:
        assert (
            await session.scalar(sa.text("SELECT directory_topic FROM mcp_servers WHERE id=:id"), {"id": installed.id})
            == "tools"
        )

    async with (await get_database()).async_session_factory() as session:
        audit = (
            await session.execute(
                sa.text(
                    'SELECT actor_user_id,"before","after" FROM admin_audit_events '
                    "WHERE resource_id=:id AND action='mcp_server.directory_updated'"
                ),
                {"id": item.id},
            )
        ).one()
        assert audit.actor_user_id == admin.user_id
        assert audit.before == {"directory_topic": "tools"} and audit.after == {"directory_topic": "designs"}
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM admin_audit_events WHERE resource_id=:id "
                    "AND action='mcp_server.directory_updated'"
                ),
                {"id": installed.id},
            )
            == 0
        )
    app.dependency_overrides[get_current_user] = lambda: directory_world.principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.patch(f"/api/v1/mcp-servers/{item.id}/directory", json={"topic": "tools"})
        assert denied.status_code == 403, denied.text
    app.dependency_overrides[get_current_user] = lambda: admin.model_copy(update={"token_use": "runtime_session"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        delegated = await client.patch(f"/api/v1/mcp-servers/{item.id}/directory", json={"topic": "tools"})
        assert delegated.status_code == 403, delegated.text
    app.dependency_overrides[get_current_user] = lambda: admin

    async def fail_audit(*_args, **_kwargs):
        raise RuntimeError("injected audit persistence failure")

    with monkeypatch.context() as failure:
        failure.setattr("agentflow_core.database.admin_audit_store.record_audit_event_in_session", fail_audit)
        failure.setattr("agentflow_core.app.endpoints.integration_actions.record_audit_event_in_session", fail_audit)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            failed = await client.patch(f"/api/v1/mcp-servers/{item.id}/directory", json={"topic": "planning"})
            assert failed.status_code == 500, failed.text
    async with (await get_database()).async_session_factory() as session:
        assert (
            await session.scalar(sa.text("SELECT directory_topic FROM mcp_servers WHERE id=:id"), {"id": item.id})
            == "designs"
        )
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM admin_audit_events WHERE resource_id=:id "
                    "AND action='mcp_server.directory_updated'"
                ),
                {"id": item.id},
            )
            == 1
        )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        deleted = await client.delete(f"/api/v1/mcp-servers/{item.id}")
        assert deleted.status_code == 204, deleted.text
    final = await prompt_block_registry.build_blocks(
        directory_world.agent_id, names=["integration_directory"], raise_on_error=True
    )
    assert f"mcp:{item.id}" not in final["integration_directory"]


@pytest.mark.parametrize("catalog_id", ["linear", "x_api"])
async def test_catalog_install_records_provenance_atomically_and_preserves_custom_oauth(
    directory_world, monkeypatch, catalog_id
):
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.mcp_servers import router
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.config.settings import settings

    monkeypatch.setattr(settings, "MCP_OAUTH_PUBLIC_CALLBACK_URL", "https://api.example.com/api/v1/mcp/oauth/callback")
    monkeypatch.setattr(settings, "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", "")
    monkeypatch.setattr(settings, "MCP_OAUTH_COMPLETION_ORIGINS", "https://app.example.com")
    admin = authenticated_principal_fixture(
        user_id=directory_world.principal.user_id, tenant_name=directory_world.tenant, token_scopes=["agentflow:admin"]
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        installed = await client.post(f"/api/v1/mcp-servers/catalog/{catalog_id}/install")
        assert installed.status_code == 200, installed.text
        server_id = installed.json()["id"]
        saved = await McpService.get_server(server_id)
        assert saved.catalog_id == catalog_id
        assert saved.auth_type == ("oauth" if catalog_id == "linear" else "static_headers")
        if catalog_id == "linear":
            assert saved.oauth_scopes == "read write"
            await McpService.update_server(
                server_id,
                endpoint_url="https://custom.example.com/mcp",
                oauth_issuer="https://custom.example.com",
                oauth_client_id="registered-client",
                oauth_scopes="read",
            )
            repeated = await client.post("/api/v1/mcp-servers/catalog/linear/install")
            assert repeated.status_code == 200, repeated.text
            assert repeated.json()["id"] == server_id
            saved = await McpService.get_server(server_id)
            assert saved.endpoint_url == "https://custom.example.com/mcp"
            assert saved.oauth_client_id == "registered-client"
            assert saved.oauth_issuer == "https://custom.example.com"
            assert saved.oauth_scopes == "read"
            assert saved.catalog_id is None


@pytest.mark.parametrize(
    "credential_status,expected",
    [(None, "not_connected"), ("active", "connecting"), ("pending_projection", "connecting")],
)
async def test_initial_catalog_assignment_waits_for_import_without_hiding_connect(
    directory_world, credential_status, expected
):
    item = await server(directory_world, auth="oauth", assigned=True)
    if credential_status is not None:
        credential = await McpService.upsert_credential(
            server_id=item.id,
            credential_scope="user",
            user_id=directory_world.principal.user_id,
            auth_type="oauth",
            payload={"tokens": {"access_token": "fixture-access", "token_type": "Bearer"}},
            status="active",
            background_safe=False,
            refreshable=False,
        )
        async with (await get_database()).async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE mcp_credentials SET status=:status WHERE id=:id"),
                {"status": credential_status, "id": credential.id},
            )
    async with (await get_database()).async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE agent_mcp_servers SET initial_import_pending=true WHERE agent_id=:agent AND server_id=:server"
            ),
            {"agent": directory_world.agent_id, "server": item.id},
        )
        states = await resolve_integration_states(
            session,
            principal=directory_world.principal,
            agent_id=directory_world.agent_id,
            entry_ids=[f"mcp:{item.id}"],
        )
    assert states[0].state == expected
    assert [action.kind for action in states[0].actions] == (["connect"] if credential_status is None else [])


@pytest.mark.parametrize("refreshable", [False, True])
async def test_expired_oauth_preflight_offers_reconnect_only_when_refresh_is_impossible(directory_world, refreshable):
    from datetime import timedelta

    from agentflow_core.utils.datetime_utils import utc_now_aware

    item = await server(directory_world, auth="oauth", assigned=True)
    credential = await McpService.upsert_credential(
        server_id=item.id,
        credential_scope="user",
        user_id=directory_world.principal.user_id,
        auth_type="oauth",
        payload={
            "tokens": {
                "access_token": "expired-access",
                "token_type": "Bearer",
                "expires_at": (utc_now_aware() - timedelta(seconds=1)).isoformat(),
            }
        },
        status="active",
        background_safe=False,
        refreshable=refreshable,
    )
    offer = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world),
        entry_ids=[f"mcp:{item.id}"],
        topic="documents",
        trigger="user_asked",
        origin="suggestion",
    )
    if refreshable:
        assert offer.payload is None and offer.result["status"] == "ready"
    else:
        assert offer.payload["entries"][0]["state"] == "needs_reauth"
        assert [action["kind"] for action in offer.payload["entries"][0]["actions"]] == ["reconnect"]
    stored = await McpService.get_credential(
        server_id=item.id, credential_id=credential.id, user_id=directory_world.principal.user_id
    )
    assert stored.status == "active"


async def test_offer_dedup_fetches_one_history_projection_after_many_cards(directory_world):
    first = await offer_integrations(
        principal=directory_world.principal,
        runtime=runtime(directory_world),
        entry_ids=["mcp:linear"],
        topic="issues",
        trigger="user_asked",
        origin="suggestion",
    )
    async with (await get_database()).async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("""
        INSERT INTO integration_action_requests
            (id,conversation_id,agent_id,user_id,call_id,root_call_id,original_user_seq,
             topic,trigger,origin,entries,action_context,created_at)
        SELECT gen_random_uuid(),seed.conversation_id,seed.agent_id,seed.user_id,
               'history-call-'||i,'history-root-'||i,seed.original_user_seq,
               seed.topic,seed.trigger,seed.origin,seed.entries,seed.action_context,
               seed.created_at - i * interval '1 second'
        FROM integration_action_requests seed CROSS JOIN generate_series(1,500) i
        WHERE seed.id=:id
        """),
            {"id": parse_action_request_id(first.payload["id"])},
        )
    db = await get_database()
    counts = []

    def count(_conn, cursor, statement, _parameters, _context, _many):
        if "integration_action_requests" in statement and statement.lstrip().startswith("SELECT"):
            counts.append(cursor.rowcount)

    event.listen(db.engine.sync_engine, "after_cursor_execute", count)
    try:
        repeated = await offer_integrations(
            principal=directory_world.principal,
            runtime=runtime(directory_world, turn="later-root"),
            entry_ids=["mcp:linear"],
            topic="issues",
            trigger="user_asked",
            origin="suggestion",
        )
    finally:
        event.remove(db.engine.sync_engine, "after_cursor_execute", count)
    assert repeated.payload is None and repeated.result["status"] == "already_offered"
    assert counts == [1]


async def test_transport_outage_cannot_erase_unresolved_auth_evidence(directory_world):
    entry_id = "mcp:linear"
    async with (await get_database()).async_session_factory() as session, session.begin():
        await record_integration_failure(
            session,
            user_id=directory_world.principal.user_id,
            agent_id=directory_world.agent_id,
            entry_id=entry_id,
            reason="missing_capabilities",
            missing_capabilities=("write",),
        )
        await session.execute(
            sa.text(
                "UPDATE integration_failure_ledger SET last_failure_at=now()-interval '1 minute' "
                "WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
            ),
            {"user": directory_world.principal.user_id, "agent": directory_world.agent_id, "entry": entry_id},
        )
        original = (
            await session.execute(
                sa.text(
                    "SELECT last_failure_at,reason,missing_capabilities,consecutive_failures "
                    "FROM integration_failure_ledger WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
                ),
                {"user": directory_world.principal.user_id, "agent": directory_world.agent_id, "entry": entry_id},
            )
        ).one()
        for _ in range(4):
            await record_integration_failure(
                session,
                user_id=directory_world.principal.user_id,
                agent_id=directory_world.agent_id,
                entry_id=entry_id,
                reason="transport",
            )
        after = (
            await session.execute(
                sa.text(
                    "SELECT last_failure_at,reason,missing_capabilities,consecutive_failures "
                    "FROM integration_failure_ledger WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
                ),
                {"user": directory_world.principal.user_id, "agent": directory_world.agent_id, "entry": entry_id},
            )
        ).one()
        assert after == original
        assert (
            after.reason == "missing_capabilities"
            and after.missing_capabilities == ["write"]
            and after.consecutive_failures == 0
        )
        await record_integration_success(
            session,
            user_id=directory_world.principal.user_id,
            entry_id=entry_id,
            auth_succeeded=True,
            granted_capabilities=("write",),
        )
        await record_integration_failure(
            session,
            user_id=directory_world.principal.user_id,
            agent_id=directory_world.agent_id,
            entry_id=entry_id,
            reason="protocol",
        )
        recovered = (
            await session.execute(
                sa.text(
                    "SELECT reason,missing_capabilities,consecutive_failures FROM integration_failure_ledger "
                    "WHERE user_id=:user AND agent_id=:agent AND entry_id=:entry"
                ),
                {"user": directory_world.principal.user_id, "agent": directory_world.agent_id, "entry": entry_id},
            )
        ).one()
        assert recovered == ("protocol", [], 1)
