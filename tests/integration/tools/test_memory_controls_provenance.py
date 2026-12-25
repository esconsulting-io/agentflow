"""Independent memory consent and authorized, current source evidence on real tenant storage."""

import importlib
import json
from types import SimpleNamespace

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import event

from agentflow_core._migration_imports import migration_imports
from agentflow_core.bundled.tools.memory.memory_tools import recall_memory, save_memory
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_async_session, get_database, tenant_context
from agentflow_core.execution.request_preparation import _isolate_evaluation_settings, build_request_context
from agentflow_core.execution.scoped_runtime import effective_memory_policy
from agentflow_core.first_party.builtins.read_conversation import read_conversation
from agentflow_core.first_party.builtins.search_past_conversations import search_past_conversations
from agentflow_core.memory.provenance import accessible_memory_sources
from agentflow_core.memory.sleep_time import _memory_learning_enabled
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities
from agentflow_core.settings.settings_service import SettingsService
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.memory_wiki_harness import Tenant, tool_error, tool_result

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]


@pytest.mark.parametrize("use_memory,search", [(False, True), (True, False), (False, False), (True, True)])
async def test_independent_controls_survive_child_and_durable_tool_snapshot(
    tenant: Tenant, use_memory: bool, search: bool
):
    principal = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    async with tenant_context(tenant.name):
        settings = await SettingsService().update_settings(
            tenant.user_id,
            SettingsPatch.model_validate(
                {
                    "capabilities": {
                        "memoryEnabled": use_memory,
                        "chatSearchEnabled": search,
                        "memoryLearningEnabled": False,
                    }
                }
            ),
        )
        context = build_request_context(current_user=principal, user_settings=settings, user_timezone=None)
        restored = ToolRuntimeSnapshot.from_payload(
            ToolRuntimeSnapshot.from_request_context(context.for_child_agent()).to_payload()
        ).to_request_context()
        policy = effective_memory_policy(
            MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True),
            None,
            principal,
            memory_enabled=restored.memory_enabled,
            chat_search_enabled=restored.chat_search_enabled,
        )
        assert (policy.include_user_core, policy.archival_auto_recall, policy.conversation_auto_recall) == (
            use_memory,
            use_memory,
            search,
        )
        assert await _memory_learning_enabled(tenant.user_id) is False
        isolated = _isolate_evaluation_settings(SimpleNamespace(session_context=None), settings, is_evaluation=True)
        assert isolated["capabilities"] == {
            "memoryEnabled": False,
            "memoryLearningEnabled": False,
            "chatSearchEnabled": False,
        }
    conversation_id = await tenant.create_conversation()
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            assert await load_follow_up_memory_capabilities(conversation_id, tenant.user_id) == {
                "memory_enabled": use_memory,
                "chat_search_enabled": search,
            }
        finally:
            clear_context()
    async with tenant_context(tenant.name):
        db = await get_database()
        main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
        assert main_agent is not None
    result = await tenant.run(
        search_past_conversations,
        {"query": "unmatchedcodename"},
        agent_id=main_agent.id,
        memory_enabled=use_memory,
        chat_search_enabled=search,
    )
    if search:
        assert "No matching past conversations" in tool_result(result)
    else:
        assert tool_error(result)["error_type"] == "CHAT_SEARCH_DISABLED"
    past = await tenant.run(
        read_conversation,
        {"target_conversation_id": conversation_id},
        agent_id=main_agent.id,
        memory_enabled=use_memory,
        chat_search_enabled=search,
    )
    if search:
        assert "[end_of_conversation]" in tool_result(past)
    else:
        assert tool_error(past)["error_type"] == "CHAT_SEARCH_DISABLED"
    current = await tenant.run(
        read_conversation,
        {"target_conversation_id": conversation_id},
        agent_id=main_agent.id,
        conversation_id=conversation_id,
        memory_enabled=use_memory,
        chat_search_enabled=search,
    )
    assert "[end_of_conversation]" in tool_result(current)


async def test_learning_off_still_allows_explicit_save_and_recall(tenant: Tenant):
    async with tenant_context(tenant.name):
        await SettingsService().update_settings(
            tenant.user_id, SettingsPatch.model_validate({"capabilities": {"memoryLearningEnabled": False}})
        )
        assert await _memory_learning_enabled(tenant.user_id) is False
    tool_result(await tenant.run(save_memory, {"content": "User prefers metric units."}))
    saved = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))
    assert [item["content"] for item in saved["memories"]] == ["User prefers metric units."]


async def test_recall_sources_follow_corrections_and_hide_inaccessible_chats(tenant: Tenant):
    original = await tenant.create_conversation()
    correction = await tenant.create_conversation()
    foreign = await tenant.create_conversation(user_id=tenant.other_user_id)
    tool_result(await tenant.run(save_memory, {"content": "User prefers metric units."}, conversation_id=original))
    row = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))["memories"][0]
    assert row["source_conversation_id"] == original
    tool_result(
        await tenant.run(
            save_memory,
            {
                "content": "User prefers imperial units.",
                "memory_id": row["id"],
                "expected_updated_at": row["updated_at"],
            },
            conversation_id=correction,
        )
    )
    row = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))["memories"][0]
    assert (row["source_conversation_id"], row["content"]) == (correction, "User prefers imperial units.")
    await tenant.sql(
        "UPDATE memories SET source_conversation_id = :source WHERE id = CAST(:id AS uuid)",
        {"source": foreign, "id": row["id"]},
    )
    row = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""})))["memories"][0]
    assert "source_conversation_id" not in row


async def test_source_authorization_is_one_query_for_one_or_many_ids(tenant: Tenant):
    source = await tenant.create_conversation()
    foreign = await tenant.create_conversation(user_id=tenant.other_user_id)
    async with tenant_context(tenant.name):
        db = await get_database()
        assert db.engine is not None
        queries = []

        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            queries.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            for size in (1, 50):
                queries.clear()
                source_ids = (
                    [source] if size == 1 else [source, foreign, *[f"missing-source-{i}" for i in range(size - 2)]]
                )
                assert await accessible_memory_sources(tenant.user_id, source_ids) == {source}
                assert len(queries) == 1
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize("shared", [False, True], ids=["user-settings", "tenant-settings"])
@pytest.mark.parametrize("explicit_search", [False, True], ids=["old-opt-out", "independent-opt-in"])
async def test_migration_preserves_opt_outs_and_explicit_independent_preferences(
    tenant: Tenant, shared: bool, explicit_search: bool
):
    capabilities = {"memoryEnabled": False}
    if explicit_search:
        capabilities["chatSearchEnabled"] = True
    document = json.dumps({"capabilities": capabilities})
    if shared:
        await tenant.sql("UPDATE tenant_config SET chat_settings = CAST(:settings AS jsonb)", {"settings": document})
    else:
        await tenant.sql(
            "INSERT INTO user_settings (user_id, settings) VALUES (:user, CAST(:settings AS jsonb))",
            {"user": tenant.user_id, "settings": document},
        )
    with migration_imports():
        migration = importlib.import_module("agentflow_core.migrations.versions.0457_memory_controls")
    async with tenant_context(tenant.name), get_async_session() as session:
        connection = await session.connection()

        def upgrade(sync_connection):
            with Operations.context(MigrationContext.configure(sync_connection)):
                migration.upgrade()
                migration.upgrade()

        await connection.run_sync(upgrade)
        await session.commit()
    if shared:
        [row] = await tenant.sql("SELECT chat_settings AS settings FROM tenant_config")
    else:
        [row] = await tenant.sql("SELECT settings FROM user_settings WHERE user_id = :user", {"user": tenant.user_id})
    assert row["settings"]["capabilities"] == {
        "memoryEnabled": False,
        "memoryLearningEnabled": False,
        "chatSearchEnabled": explicit_search,
    }
