from __future__ import annotations

from typing import Any

import pytest
from starlette.requests import Request

from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.channels.runtime import ChannelRuntimeRequest
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.streaming.agent_events import AgentEventStream
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock
from agentflow_core.utils.principal_ref import PrincipalRef

pytestmark = [pytest.mark.asyncio]

_PRINCIPAL_USER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.auth0.test",
    subject="auth0|alice",
    kind="human",
).user_id
TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"


async def test_slack_runtime_rejects_bare_auth0_subject() -> None:
    with pytest.raises(ValueError, match="canonical AgentFlow principal ID"):
        AgentFlowChannelRuntimeService(
            bot_provider="slack-bot",
            budget_source_version="slack-workspace-access/v1",
            tenant_id="tenant-a",
            principal_user_id="auth0|alice",
            agent_chat_func=lambda **_kwargs: None,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("workspace_access", [False, True])
async def test_slack_and_http_adapters_share_start_service(monkeypatch, workspace_access) -> None:
    captured: dict[str, Any] = {}

    async def fake_chat(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"events": [{"type": "delta", "content": "hello"}], "conversation_id": "conv-slack"}

    from uuid import UUID

    from agentflow_core.app.endpoints.execution import chat_with_agent
    from agentflow_core.slack.identity import slack_bot_identity

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", fake_chat)

    bot_id = slack_bot_identity("tenant-a", UUID("6dc1ee48-3877-4ab7-a9e6-1a62ff72820b")).user_id
    service = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        charged_principal_id=bot_id if workspace_access else None,
        email="alice@example.com",
        name="Alice",
    )
    request = ChannelRuntimeRequest(
        agent_ref=MAIN_AGENT_NAME,
        message="hello",
        message_id="slack_msg_123",
        prompt_blocks=[InlinePromptBlock(name="channel_context", body="Verified channel metadata")],
        origin_type="slack_thread",
        origin_id="slack:T123:C123:171.123",
        origin_metadata={"team_id": "T123"},
        context_refs=[{"ref_system": "slack", "ref_type": "public_channel", "ref_id": "C123"}],
        attachment_ids=[TEST_ATTACHMENT_ID],
        session_context={"slack": {"team_id": "T123"}},
        conversation_id="conv-existing",
    )

    async def resolve_agent(_agent_ref: str) -> str | None:
        return "agent-db-main"

    monkeypatch.setattr("agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _tenant: None)
    events = [event async for event in service.stream_turn(request)]

    assert events == [{"type": "delta", "content": "hello"}]
    assert captured["id"] == "agent-db-main"
    assert captured["credentials"] is None
    assert captured["current_user"].tenant_name == "tenant-a"
    assert captured["current_user"].user_id == _PRINCIPAL_USER_ID
    budget = captured["current_user"].runtime_budget_context
    assert budget.funder_subject.subject_id == "tenant-a"
    assert budget.guardrail_identity.user_id == (bot_id if workspace_access else _PRINCIPAL_USER_ID)
    assert budget.charged_principal_id == (bot_id if workspace_access else None)
    if workspace_access:
        assert budget.guardrail_identity.source_version == "slack-workspace-access/v1"
    assert budget.actor_subject.subject_id == _PRINCIPAL_USER_ID
    payload = captured["request"]
    assert payload.prompt_blocks == request.prompt_blocks
    assert payload.prompt_blocks[0].message == "user"
    assert payload.prompt_blocks[0].scope == "turn"
    assert payload.stream is True
    assert payload.verbose is True
    assert payload.conversation_id == "conv-existing"
    assert payload.origin_type == "slack_thread"
    assert payload.origin_id == "slack:T123:C123:171.123"
    assert payload.attachment_ids == [TEST_ATTACHMENT_ID]
    assert payload.context_refs == [{"ref_system": "slack", "ref_type": "public_channel", "ref_id": "C123"}]
    assert service.last_conversation_id == "conv-slack"
    assert captured["allow_root_agent_switch"] is True
    slack_call = captured.copy()
    http_request = Request({"type": "http", "headers": []})
    await chat_with_agent(
        http_request=http_request,
        request=payload,
        id="agent-db-main",
        current_user=slack_call["current_user"],
        credentials=None,
    )
    assert slack_call["http_request"] is None
    from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response

    assert slack_call["delivery"] is None
    assert captured == {**slack_call, "http_request": http_request, "delivery": agent_turn_http_response}


async def test_slack_runtime_adapter_yields_owned_public_events(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_events():
        yield {"type": "stream_accepted", "content": {"conversation_id": "conv-slack", "message_id": "slack_msg_123"}}
        yield {"type": "delta", "content": "hello "}
        yield {"type": "delta", "content": "wörld"}
        yield {"type": "end", "content": {"result": "hello world"}}

    async def fake_chat(**kwargs: Any) -> AgentEventStream:
        captured.update(kwargs)
        return AgentEventStream(fake_events())

    service = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        agent_chat_func=fake_chat,
    )
    request = ChannelRuntimeRequest(
        agent_ref=MAIN_AGENT_NAME,
        message="hello",
        message_id="slack_msg_123",
        origin_type="slack_thread",
        origin_id="slack:T123:C123:171.123",
        origin_metadata={"team_id": "T123"},
        context_refs=[],
        attachment_ids=None,
        session_context={"slack": {"team_id": "T123"}},
    )

    async def resolve_agent(_agent_ref: str) -> str | None:
        return "agent-db-main"

    monkeypatch.setattr("agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _tenant: None)

    events = [event async for event in service.stream_turn(request)]

    assert captured["request"].stream is True
    assert service.last_conversation_id == "conv-slack"
    assert events == [
        {
            "type": "stream_accepted",
            "content": {"conversation_id": "conv-slack", "message_id": "slack_msg_123"},
            "seq": 0,
        },
        {"type": "delta", "content": "hello ", "seq": 1},
        {"type": "delta", "content": "wörld", "seq": 2},
        {"type": "end", "content": {"result": "hello world"}, "seq": 3},
    ]


async def test_slack_runtime_adapter_rejects_unresolved_agent_ref(monkeypatch) -> None:
    async def fake_chat(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("unresolved Slack agent refs must not reach chat")

    async def resolve_agent(_agent_ref: str) -> None:
        return None

    monkeypatch.setattr("agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _tenant: None)

    service = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        agent_chat_func=fake_chat,
    )
    request = ChannelRuntimeRequest(
        agent_ref="SlackAgent",
        message="hello",
        message_id="slack_msg_123",
        origin_type="slack_thread",
        origin_id="slack:T123:C123:171.123",
        origin_metadata={"team_id": "T123"},
        context_refs=[],
        attachment_ids=None,
        session_context={"slack": {"team_id": "T123"}},
    )

    with pytest.raises(RuntimeError, match="Channel runtime agent ref 'SlackAgent' could not be resolved"):
        _ = [event async for event in service.stream_turn(request)]


async def test_slack_consumer_disconnect_releases_chat_capacity_and_closes_source(monkeypatch):
    import asyncio

    from agentflow_core.streaming.capacity import SseSlotLease

    closed = asyncio.Event()

    async def chat_events():
        try:
            yield {"type": "delta", "content": "working"}
            await asyncio.Event().wait()
        finally:
            closed.set()

    capacity = asyncio.BoundedSemaphore(1)
    await capacity.acquire()

    async def start(**_kwargs):
        return AgentEventStream(chat_events(), lease=SseSlotLease(capacity))

    async def resolve(_ref):
        return "agent-db-main"

    monkeypatch.setattr("agentflow_core.app.channel_runtime.resolve_agent_db_id_by_name_or_id", resolve)
    monkeypatch.setattr("agentflow_core.app.channel_runtime.set_current_tenant", lambda _tenant: None)
    service = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        agent_chat_func=start,
    )
    frames = service.stream_turn(
        ChannelRuntimeRequest(
            agent_ref=MAIN_AGENT_NAME,
            message="hello",
            message_id="slack-close",
            origin_type="slack_thread",
            origin_id="slack:T:C:123",
            origin_metadata={},
            context_refs=[],
            attachment_ids=None,
            session_context={},
        )
    )
    assert (await anext(frames))["content"] == "working"
    await frames.aclose()
    assert closed.is_set()
    assert not capacity.locked()


async def test_unread_native_stream_close_releases_its_admitted_capacity():
    import asyncio

    from agentflow_core.streaming.capacity import SseSlotLease

    async def unread_source():
        raise AssertionError("Closing an unread subscriber must not consume its source")
        yield  # pragma: no cover

    capacity = asyncio.BoundedSemaphore(1)
    await capacity.acquire()
    stream = AgentEventStream(unread_source(), lease=SseSlotLease(capacity))
    await stream.aclose()
    assert not capacity.locked()
