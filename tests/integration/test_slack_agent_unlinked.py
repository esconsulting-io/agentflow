"""SlackAgent is a system agent with no bundled parent; MainAgent holds the Slack work directly.

Runs against the migrated processing tenant: bootstrap converges an existing tenant's
MainAgent -> SlackAgent edge away while the SlackAgent row and custom-agent links stay,
the real history rebuilder replays a stored SlackAgent delegation into a valid provider
request, and MainAgent's real executor answers a re-issued SlackAgent call without running it.
"""

from __future__ import annotations

from datetime import datetime
import json
import uuid

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
import pytest
from sqlalchemy import text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_relationship_authority_service import get_active_sub_agent_relationships
from agentflow_core.context.message_roles import MessageRole, normalize_role
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.llm.model_dispatch import _strip_internal_message_keys
from agentflow_core.model_requests.message_seq import strip_seq_keys
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_USER = canonical_test_user_id("slack-agent-unlinked-u1")


async def _active_child_names(parent_id: str) -> set[str]:
    db = await get_database()
    relationships = await get_active_sub_agent_relationships(db, [parent_id])
    return {child.child_name for child in relationships.get(parent_id, ())}


async def test_bootstrap_unlinks_slack_agent_from_main_agent_and_keeps_the_row(processing_tenant: str) -> None:
    """Fails when bootstrap keeps an existing MainAgent -> SlackAgent edge, drops the SlackAgent row, or removes a
    custom agent's own link to SlackAgent."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    slack = await AgentDefinitionStore(db).get_agent_by_name("SlackAgent")
    assert main is not None and slack is not None
    custom_id = str(uuid.uuid4())
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO agent_subagents(parent_id,child_id,archived_at) VALUES(:p,:c,NULL) ON CONFLICT DO NOTHING"
            ),
            {"p": main.id, "c": slack.id},
        )
        await session.execute(
            text("INSERT INTO agents(id,name,is_system_agent,archived_at) VALUES(:id,:name,false,NULL)"),
            {"id": custom_id, "name": f"SlackDesk-{custom_id[:8]}"},
        )
        await session.execute(
            text("INSERT INTO agent_subagents(parent_id,child_id,archived_at) VALUES(:p,:c,NULL)"),
            {"p": custom_id, "c": slack.id},
        )
    try:
        assert "SlackAgent" in await _active_child_names(main.id)

        await bootstrap_tenant(db)

        assert "SlackAgent" not in await _active_child_names(main.id)
        assert await _active_child_names(custom_id) == {"SlackAgent"}
        assert "DefaultSubAgent" in await _active_child_names(slack.id)
        persisted = await AgentDefinitionStore(db).get_agent_by_name("SlackAgent")
        assert persisted is not None
        assert (persisted.id, persisted.is_system_agent, persisted.is_active) == (slack.id, True, True)
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": custom_id})


async def test_stored_slack_agent_delegation_replays_and_a_reissued_call_runs_nothing(processing_tenant: str) -> None:
    """Fails when a stored SlackAgent delegation drops out of MainAgent's replayed history, no longer forms a valid
    provider request without SlackAgent in the tool list, or a re-issued SlackAgent call executes or is answered
    without the redirect to MainAgent's own Slack tools."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    conversation = await ConversationService.create_conversation(title="SlackAgent delegation replay")
    started_at = datetime(2026, 10, 1, 9, 0, 0)
    stored_answer = "Priya asked in #launch for the Q3 deck; you have not replied."
    try:
        for part in (
            ConversationPartData(
                id=f"u1-{conversation.id}",
                conversation_id=conversation.id,
                part_type="user",
                seq=1,
                content="What do I owe people in Slack?",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"sr-{conversation.id}",
                conversation_id=conversation.id,
                part_type="sub_agent_request",
                seq=2,
                call_id="call_slack_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="SlackAgent",
                input_data={"message": "Find requests addressed to the user that they have not answered."},
                status="running",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"sp-{conversation.id}",
                conversation_id=conversation.id,
                part_type="sub_agent_response",
                seq=3,
                call_id="call_slack_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="SlackAgent",
                output_data={"response": stored_answer},
                status="completed",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"a1-{conversation.id}",
                conversation_id=conversation.id,
                part_type="agent_text",
                seq=4,
                call_id="root_1",
                content=stored_answer,
                started_at=started_at,
            ),
        ):
            await insert_historical_conversation_parts(part)

        history = await history_rebuilder.rebuild(conversation.id)

        tool_calls = [call for message in history for call in message.get("tool_calls") or []]
        assert [call["function"]["name"] for call in tool_calls] == ["SlackAgent"]
        tool_messages = [message for message in history if normalize_role(message.get("role")) == MessageRole.TOOL]
        assert [message["tool_call_id"] for message in tool_messages] == [tool_calls[0]["id"]]
        assert stored_answer in tool_messages[0]["content"]

        async with tenant_context(processing_tenant):
            set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_USER)
            try:
                main_agent_id = (await AgentDefinitionStore(db).get_agent_by_name("MainAgent")).id
                agent = await AgentFactory.create_from_db(main_agent_id)
                main_tool_names = agent._tool_names_from_definitions(agent.tool_manager.list_tools())
                executor = ToolExecutor(
                    tool_manager=agent.tool_manager,
                    memory_manager=agent.memory_manager,
                    agent_name=agent.name,
                    agent_id=main_agent_id,
                    allowed_tool_names=main_tool_names,
                )
                context = ExecutionContext(call_id="root-2", root_call_id="root-2")
                reissued = [
                    {
                        "id": "call_slack_2",
                        "type": "function",
                        "function": {"name": "SlackAgent", "arguments": json.dumps({"message": "post it"})},
                    }
                ]
                [event async for event in executor.execute(tool_calls=reissued, context=context)]
            finally:
                clear_context()

        assert "SlackAgent" not in main_tool_names
        results = [json.loads(m["content"]) for m in context.conversation_history if m.get("role") == "tool"]
        assert [(result["error_type"], result["error_message"]) for result in results] == [
            (
                "TOOL_RETIRED",
                "SlackAgent is not a sub-agent of this agent. Do the Slack work directly with your Slack search, "
                "read and send tools; if you have none, tell the user Slack is not connected for this agent.",
            )
        ]

        wire: list[dict] = [{"role": MessageRole.SYSTEM, "content": "You are AgentFlow's root agent."}]
        for message in strip_seq_keys(history):
            outbound = dict(message)
            outbound["role"] = normalize_role(outbound.get("role"))
            _strip_internal_message_keys(outbound, keep_runtime_context_marker=False)
            wire.append(outbound)
        wire.append({"role": MessageRole.USER, "content": "Reply to Priya for me."})
        read_conversation = agent.tool_manager.get_tool("read_conversation")
        assert read_conversation is not None
        config = AnthropicConfig()
        model = "claude-haiku-4-5-20251001"
        optional_params = config.map_openai_params(
            non_default_params={"tools": [read_conversation.get_tool_definition()], "max_tokens": 256},
            optional_params={},
            model=model,
            drop_params=False,
        )
        body = config.transform_request(
            model=model, messages=wire, optional_params=optional_params, litellm_params={}, headers={}
        )
        blocks = [block for message in body["messages"] for block in message["content"] if isinstance(block, dict)]
        tool_use = [block for block in blocks if block.get("type") == "tool_use"]
        tool_result = [block for block in blocks if block.get("type") == "tool_result"]
        assert [block["name"] for block in tool_use] == ["SlackAgent"]
        assert [block["tool_use_id"] for block in tool_result] == [tool_use[0]["id"]]
    finally:
        await ConversationService.delete_conversation(conversation.id)
