from __future__ import annotations

from typing import Any

import pytest
from starlette.responses import StreamingResponse

from app.slack_runtime import AgentFlowSlackRuntimeService
from config.settings import MAIN_AGENT_NAME
from framework.identity.principal import PrincipalRef
from framework.slack.agent_bridge import SlackRuntimeRequest

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]

_PRINCIPAL_USER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.auth0.test",
    subject="auth0|alice",
    kind="human",
).user_id
TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"


async def test_slack_runtime_rejects_bare_auth0_subject() -> None:
    with pytest.raises(ValueError, match="canonical AgentFlow principal ID"):
        AgentFlowSlackRuntimeService(
            tenant_id="tenant-a",
            principal_user_id="auth0|alice",
            agent_chat_func=lambda **_kwargs: None,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("workspace_access", [False, True])
async def test_slack_runtime_adapter_invokes_existing_chat_path(monkeypatch, workspace_access) -> None:
    captured: dict[str, Any] = {}

    async def fake_chat(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"events": [{"type": "delta", "content": "hello"}], "conversation_id": "conv-slack"}

    from uuid import UUID

    from framework.slack.identity import slack_bot_identity

    bot_id = slack_bot_identity("tenant-a", UUID("6dc1ee48-3877-4ab7-a9e6-1a62ff72820b")).user_id
    service = AgentFlowSlackRuntimeService(
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        charged_principal_id=bot_id if workspace_access else None,
        email="alice@example.com",
        name="Alice",
        agent_chat_func=fake_chat,
    )
    request = SlackRuntimeRequest(
        agent_ref=MAIN_AGENT_NAME,
        message="hello",
        message_id="slack_msg_123",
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

    monkeypatch.setattr("app.slack_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("app.slack_runtime.set_current_tenant", lambda _tenant: None)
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
    assert budget.actor_subject.subject_id == _PRINCIPAL_USER_ID
    payload = captured["request"]
    assert payload.stream is True
    assert payload.verbose is True
    assert payload.conversation_id == "conv-existing"
    assert payload.origin_type == "slack_thread"
    assert payload.origin_id == "slack:T123:C123:171.123"
    assert payload.attachment_ids == [TEST_ATTACHMENT_ID]
    assert payload.context_refs == [{"ref_system": "slack", "ref_type": "public_channel", "ref_id": "C123"}]
    assert service.last_conversation_id == "conv-slack"


async def test_slack_runtime_adapter_yields_streaming_response_events(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_sse_body():
        yield "retry: 5000\n\n"
        yield (
            'data: {"type":"stream_accepted","content":{"conversation_id":"conv-slack",'
            '"message_id":"slack_msg_123"}}\n\n'
        )
        yield 'id: 1\ndata: {"type":"delta","content":"hello "}\n\n'
        yield b'data: {"type":"delta","content":"world"}\n\n: heartbeat\n\n'
        yield 'data: {"type":"end","content":{"result":"hello world"}}\n\n'

    async def fake_chat(**kwargs: Any) -> StreamingResponse:
        captured.update(kwargs)
        return StreamingResponse(fake_sse_body(), media_type="text/event-stream")

    service = AgentFlowSlackRuntimeService(
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        agent_chat_func=fake_chat,
    )
    request = SlackRuntimeRequest(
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

    monkeypatch.setattr("app.slack_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("app.slack_runtime.set_current_tenant", lambda _tenant: None)

    events = [event async for event in service.stream_turn(request)]

    assert captured["request"].stream is True
    assert service.last_conversation_id == "conv-slack"
    assert events == [
        {"type": "stream_accepted", "content": {"conversation_id": "conv-slack", "message_id": "slack_msg_123"}},
        {"type": "delta", "content": "hello "},
        {"type": "delta", "content": "world"},
        {"type": "end", "content": {"result": "hello world"}},
    ]


async def test_slack_runtime_adapter_rejects_unresolved_agent_ref(monkeypatch) -> None:
    async def fake_chat(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("unresolved Slack agent refs must not reach chat")

    async def resolve_agent(_agent_ref: str) -> None:
        return None

    monkeypatch.setattr("app.slack_runtime.resolve_agent_db_id_by_name_or_id", resolve_agent)
    monkeypatch.setattr("app.slack_runtime.set_current_tenant", lambda _tenant: None)

    service = AgentFlowSlackRuntimeService(
        tenant_id="tenant-a",
        principal_user_id=_PRINCIPAL_USER_ID,
        agent_chat_func=fake_chat,
    )
    request = SlackRuntimeRequest(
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

    with pytest.raises(RuntimeError, match="Slack runtime agent ref 'SlackAgent' could not be resolved"):
        _ = [event async for event in service.stream_turn(request)]
