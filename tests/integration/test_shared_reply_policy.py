"""Exercise shared chat delivery through the funded, detached chat runtime and persisted history."""

from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.agent_catalog.shared_registry import agent_registry_slot
from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import ConversationPart, ConversationRun
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.slack.agent_bridge import SlackAgentBridge
from agentflow_core.slack.events import normalize_slack_event
from agentflow_core.slack.identity import slack_bot_identity

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest_asyncio.fixture(params=["when_relevant", "mentions_only", "always"])
async def shared_agent(request, funded_agent_runtime):
    from agentflow_core.agents.configuration_service import AgentConfigurationService

    state = funded_agent_runtime
    mode = request.param
    if mode != "when_relevant":
        await AgentConfigurationService.update_agent(state.agent_id, {"reply_mode": mode})
    first = {"mentions_only": [], "always": ["Understood."], "when_relevant": ["<no_reply/>"]}[mode]
    state.replies[:] = [*first, "Teal."]
    expected = ["Understood."] if mode == "always" else []
    with agent_registry_slot.override(DatabaseBackedRegistry()), bound_scope_partition(state.partition):
        yield state, mode, len(first), expected


@pytest.mark.parametrize("peer", [False, True], ids=["human", "peer"])
async def test_thread_listens_then_uses_the_message_on_a_direct_mention(shared_agent, peer):
    state, mode, first_calls, expected = shared_agent
    posts = []

    class Slack:
        async def chat_postMessage(self, **kwargs):
            posts.append(kwargs)
            return {"ok": True, "ts": "1737677022.000001"}

    actor = state.owner
    receiver = uuid4()
    if peer:
        actor = slack_bot_identity(state.tenant, uuid4()).user_id
        await ConversationService.upsert_grant(
            conversation_id=state.cid,
            grantee_type="user",
            grantee_id=actor,
            access_level="editor",
            grant_source="slack_thread",
            granted_by_user_id=actor,
        )
    runtime = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id=state.tenant,
        principal_user_id=actor,
        charged_principal_id=slack_bot_identity(state.tenant, receiver).user_id if peer else None,
        peer_conversation_id=state.cid if peer else None,
    )
    bridge = SlackAgentBridge(
        runtime_service=runtime, slack_client=Slack(), agent_ref=state.agent_id, streaming_enabled=False
    )
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "EvSide",
            "event": {
                "type": "message",
                "channel_type": "channel",
                "channel": "C123",
                "user": "U123",
                "thread_ts": "1737677000.000001",
                "ts": "1737677020.000002",
                "text": "Sam, I prefer teal.",
            },
        }
    )
    assert turn is not None
    turn.origin_metadata["slack_bot_id"] = str(receiver)
    await bridge.handle_turn(turn, conversation_id=state.cid)
    assert [post["markdown_text"] for post in posts] == expected
    assert len(state.provider_calls) == first_calls
    if first_calls:
        assert ("<no_reply/>" in str(state.provider_calls[0])) == (mode == "when_relevant")
    follow_up = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "EvMention",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "thread_ts": "1737677000.000001",
                "ts": "1737677030.000001",
                "text": "<@UAPP> Which color?",
            },
        }
    )
    assert follow_up is not None
    follow_up.origin_metadata["slack_bot_id"] = str(receiver)
    assert await bridge.handle_turn(follow_up, conversation_id=state.cid) == "Teal."
    assert bridge.delivered_ts == "1737677022.000001"
    assert [post["markdown_text"] for post in posts] == [*expected, "Teal."]
    assert len(state.provider_calls) == first_calls + 1
    assert "I prefer teal." in str(state.provider_calls[-1])
    assert ("<no_reply/>" in str(state.provider_calls[-1])) == (mode == "when_relevant")
    async with get_async_session() as session:
        statuses = await session.scalars(
            sa.select(ConversationRun.status).where(ConversationRun.conversation_id == state.cid)
        )
        assert list(statuses) == ["completed", "completed"]
        rows = await session.execute(
            sa.select(ConversationPart.part_type, ConversationPart.content)
            .where(
                ConversationPart.conversation_id == state.cid,
                ConversationPart.part_type.in_(["user", "agent_text"]),
            )
            .order_by(ConversationPart.seq)
        )
        assert rows.all() == [
            ("user", turn.text),
            *(("agent_text", text) for text in expected),
            ("user", follow_up.text),
            ("agent_text", "Teal."),
        ]


async def test_teams_follow_up_can_decline_and_explicit_mention_replies(shared_agent):
    from dataclasses import replace
    from uuid import uuid4

    from agentflow_core.app.teams_runtime import run_teams_turn
    from agentflow_core.teams.events import TeamsChannelMessage
    from agentflow_core.teams.identity import teams_bot_identity

    state, mode, first_calls, expected = shared_agent
    principal = teams_bot_identity(state.tenant, uuid4()).user_id
    message = TeamsChannelMessage(uuid4(), "bot", "team", "channel", "root", "side", uuid4(), "I prefer teal.", False)

    async def send(event):
        return await run_teams_turn(
            tenant_id=state.tenant,
            principal_id=state.owner,
            email=None,
            charged_principal_id=principal,
            agent_id=state.agent_id,
            conversation_id=state.cid,
            message_id=event.activity_id,
            message=event,
        )

    assert await send(message) == "".join(expected)
    assert len(state.provider_calls) == first_calls
    assert await send(replace(message, mentions_bot=True, activity_id="direct", text="Which color?")) == "Teal."
    assert len(state.provider_calls) == first_calls + 1
    assert "I prefer teal." in str(state.provider_calls[-1])
    assert ("<no_reply/>" in str(state.provider_calls[-1])) == (mode == "when_relevant")


async def test_direct_chat_can_listen_then_answer_without_a_channel_policy(shared_agent):
    from contextlib import aclosing

    from agentflow_core.app.agent_chat_execution import start_agent_chat
    from agentflow_core.app.endpoints.shared import BaseAgentRequest
    from tests.fixtures.principals import authenticated_principal_fixture

    state, mode, _, _ = shared_agent
    principal = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    optional = mode == "when_relevant"
    state.replies[:] = ["<no_reply/>" if optional else "Noted.", "Teal."]
    first = BaseAgentRequest(
        stream=True,
        conversation_id=state.cid,
        message_id="direct-one",
        message="The color is teal. Do not reply to this message.",
    )
    async with aclosing(await start_agent_chat(first, id=state.agent_id, current_user=principal)) as stream:
        events = [event async for event in stream]
    assert len(state.provider_calls) == 1
    assert ("<no_reply/>" in str(state.provider_calls[0])) == optional
    assert "<no_reply/>" not in str(events)
    async with get_async_session() as session:
        status = await session.scalar(
            sa.select(ConversationRun.status).where(ConversationRun.conversation_id == state.cid)
        )
        assert status == "completed"
        rows = await session.scalars(
            sa.select(ConversationPart.content).where(
                ConversationPart.conversation_id == state.cid,
                ConversationPart.part_type == "agent_text",
            )
        )
        assert rows.all() == ([] if optional else ["Noted."])
    response = await start_agent_chat(
        first.model_copy(update={"message_id": "direct-two", "message": "What color?", "stream": False}),
        id=state.agent_id,
        current_user=principal,
    )
    assert response["assistant_message"] == "Teal."
    assert len(state.provider_calls) == 2
    assert "The color is teal." in str(state.provider_calls[-1])
