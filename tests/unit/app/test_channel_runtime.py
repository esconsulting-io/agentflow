"""Verified channel actors retain separate actor, payer and output contracts."""

from uuid import UUID

import pytest

from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.app.teams_runtime import run_teams_turn
from agentflow_core.slack.identity import slack_bot_identity
from agentflow_core.teams.events import TeamsChannelMessage
from agentflow_core.teams.identity import teams_bot_identity
from agentflow_core.utils.principal_ref import PrincipalRef

ACTOR = PrincipalRef(provider="auth0", issuer="https://tenant.auth0.test", subject="alice", kind="human").user_id
BOT_ID = UUID("d9d5388a-4160-4fb5-8891-671823419cb1")


@pytest.mark.parametrize("provider,identity", [("slack-bot", slack_bot_identity), ("teams-bot", teams_bot_identity)])
@pytest.mark.parametrize("invalid", ["tenant", "provider", "human", "actor"])
def test_channel_authority_rejects_unrelated_charge_and_machine_actor(provider, identity, invalid):
    charged = identity("tenant-a", BOT_ID).user_id
    actor = ACTOR
    if invalid == "tenant":
        charged = identity("tenant-b", BOT_ID).user_id
    elif invalid == "provider":
        other = teams_bot_identity if identity is slack_bot_identity else slack_bot_identity
        charged = other("tenant-a", BOT_ID).user_id
    elif invalid == "human":
        charged = ACTOR
    else:
        actor = charged
    with pytest.raises(ValueError, match="must be human|must match its provider and runtime tenant"):
        AgentFlowChannelRuntimeService(
            tenant_id="tenant-a",
            principal_user_id=actor,
            charged_principal_id=charged,
            bot_provider=provider,
            budget_source_version="channel-test/v1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,expected,error",
    [
        ({"run_status": "completed", "assistant_message": "Hello Teams"}, "Hello Teams", None),
        ({"run_status": "failed", "assistant_message": "partial"}, None, "did not complete"),
        ({"run_status": "completed", "error": {"code": "failed"}}, None, "did not complete"),
        ({"run_status": "completed", "assistant_message": ""}, None, "no visible text"),
    ],
)
async def test_teams_enters_shared_start_with_exact_actor_budget_and_text_contract(
    monkeypatch, response, expected, error
):
    captured = {}

    async def execute(**kwargs):
        captured.update(kwargs)
        return response

    async def resolve(agent_ref):
        assert agent_ref == "agent-teams"
        return agent_ref

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", execute)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", resolve)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _tenant: None)
    charged = teams_bot_identity("tenant-a", BOT_ID).user_id
    message = TeamsChannelMessage(
        tenant_id=BOT_ID,
        bot_account_id="bot",
        team_id="team",
        channel_id="channel",
        root_message_id="root",
        activity_id="reply",
        sender_id=BOT_ID,
        text="Remember the otter",
        mentions_bot=True,
    )
    kwargs = {
        "tenant_id": "tenant-a",
        "principal_id": ACTOR,
        "email": "alice@example.test",
        "charged_principal_id": charged,
        "agent_id": "agent-teams",
        "conversation_id": "conv-teams",
        "message_id": "teams-message",
        "message": message,
    }
    if error:
        with pytest.raises(RuntimeError, match=error):
            await run_teams_turn(**kwargs)
    else:
        assert await run_teams_turn(**kwargs) == expected
    assert captured["credentials"] is None
    assert captured["id"] == "agent-teams"
    principal = captured["current_user"]
    assert principal.user_id == ACTOR
    assert principal.tenant_name == "tenant-a"
    budget = principal.runtime_budget_context
    assert budget.actor_subject.subject_id == ACTOR
    assert budget.funder_subject.subject_id == "tenant-a"
    assert budget.charged_principal_id == charged
    assert budget.guardrail_identity.user_id == charged
    assert budget.guardrail_identity.source_version == "teams-channel-access/v1"
    payload = captured["request"]
    assert payload.model_fields_set == {"message", "conversation_id", "message_id", "stream", "verbose"}
    assert payload.message == message.text
    assert payload.conversation_id == "conv-teams"
    assert payload.message_id == "teams-message"
    assert payload.stream is False


@pytest.mark.parametrize("mismatch", ["conversation", "receiver", "regeneration"])
async def test_peer_cannot_reuse_thread_authority_for_another_turn(monkeypatch, mismatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from agentflow_core.channels.runtime import ChannelRuntimeRequest
    from agentflow_core.database.base import SLACK_THREAD_ORIGIN_TYPE

    start = AsyncMock()
    monkeypatch.setattr(
        "agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", AsyncMock(return_value="ag")
    )
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _: None)
    runtime = AgentFlowChannelRuntimeService(
        tenant_id="tenant-a",
        bot_provider="slack-bot",
        budget_source_version="channel-test/v1",
        principal_user_id=slack_bot_identity("tenant-a", uuid4()).user_id,
        charged_principal_id=slack_bot_identity("tenant-a", BOT_ID).user_id,
        peer_conversation_id="bound",
        agent_chat_func=start,
    )
    request = ChannelRuntimeRequest(
        agent_ref="ag",
        message="Continue",
        message_id="msg",
        origin_type=SLACK_THREAD_ORIGIN_TYPE,
        conversation_id="other" if mismatch == "conversation" else "bound",
        origin_metadata={"slack_bot_id": str(uuid4() if mismatch == "receiver" else BOT_ID)},
        regenerate_after_user_part_id="earlier" if mismatch == "regeneration" else None,
    )
    with pytest.raises(ValueError, match="verified thread"):
        await runtime.run_turn(request)
    start.assert_not_awaited()
