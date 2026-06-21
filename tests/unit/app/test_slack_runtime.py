from __future__ import annotations

from typing import Any

import pytest

from app.slack_runtime import AgentFlowSlackRuntimeService
from config.settings import MAIN_AGENT_NAME
from framework.slack.agent_bridge import SlackRuntimeRequest

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


async def test_slack_runtime_adapter_invokes_existing_chat_path() -> None:
    captured: dict[str, Any] = {}

    async def fake_chat(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"events": [{"type": "delta", "content": "hello"}], "conversation_id": "conv-slack"}

    service = AgentFlowSlackRuntimeService(
        tenant_id="tenant-a",
        auth0_user_id="auth0|alice",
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
        attachment_ids=["att_123"],
        session_context={"slack": {"team_id": "T123"}},
        conversation_id="conv-existing",
    )

    events = [event async for event in service.stream_turn(request)]

    assert events == [{"type": "delta", "content": "hello"}]
    assert captured["id"] == MAIN_AGENT_NAME
    assert captured["credentials"] is None
    assert captured["current_user"].tenant_name == "tenant-a"
    assert captured["current_user"].auth0_user_id == "auth0|alice"
    payload = captured["request"]
    assert payload.stream is False
    assert payload.conversation_id == "conv-existing"
    assert payload.origin_type == "slack_thread"
    assert payload.origin_id == "slack:T123:C123:171.123"
    assert payload.attachment_ids == ["att_123"]
    assert payload.context_refs == [{"ref_system": "slack", "ref_type": "public_channel", "ref_id": "C123"}]
    assert service.last_conversation_id == "conv-slack"
