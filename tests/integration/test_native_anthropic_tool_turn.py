"""A native Anthropic chat turn continues after the model calls a tool with no arguments."""

import json
from uuid import uuid4

import httpx
from httpx import AsyncClient
import pytest

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_agent_portability import _create, portable_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _stream(events):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
    )


def _start(body, message_id):
    return {
        "type": "message_start",
        "message": {"id": message_id, "model": body["model"], "usage": {"input_tokens": 10, "output_tokens": 0}},
    }


@pytest.mark.usefixtures("block_external_provider_http")
async def test_a_tool_call_without_arguments_is_answered_and_the_turn_replies(
    portable_api,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
):
    client, owner, _actor, db = portable_api
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-empty-input-key")
    attachments = await ToolService.get_tool_by_name("search_attachments")
    agent = await _create(client, llm_config={"model": "anthropic/claude-sonnet-4-6"}, tool_ids=[attachments.id])
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, title="Empty tool input", agent_id=agent["id"]
    )
    captured = []

    def transport(request):
        body = json.loads(request.content)
        captured.append(body)
        if body["messages"][-1]["content"][-1]["type"] != "tool_result":
            # Anthropic streams an argument-less tool call as one empty input_json_delta.
            return _stream(
                [
                    _start(body, "msg_call"),
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": "toolu_attachments",
                            "name": "search_attachments",
                            "input": {},
                        },
                    },
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": ""},
                    },
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 28}},
                    {"type": "message_stop"},
                ]
            )
        return _stream(
            [
                _start(body, "msg_answer"),
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Attachments checked."},
                },
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
                {"type": "message_stop"},
            ]
        )

    async with AsyncClient(transport=httpx.MockTransport(transport)) as provider:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider)
        response = await client.post(
            f"/api/v1/agents/{agent['id']}/chat",
            json={
                "message": "Check my attachments.",
                "message_id": str(uuid4()),
                "conversation_id": conversation.id,
                "stream": True,
            },
        )
    assert response.status_code == 200, response.text
    assert "Attachments checked." in response.text, response.text
    assert len(captured) == 2
    call = next(
        block
        for message in captured[1]["messages"]
        if message["role"] == "assistant"
        for block in message["content"]
        if block["type"] == "tool_use"
    )
    assert call == {"type": "tool_use", "id": "toolu_attachments", "name": "search_attachments", "input": {}}
    parts = await ConversationService.get_conversation_parts(conversation.id)
    request = next(part for part in parts if part.part_type == "tool_request")
    assert (request.tool_name, request.status, request.input_data) == ("search_attachments", "completed", {})
    assert any(part.part_type == "agent_text" and part.content == "Attachments checked." for part in parts)
    assert fake_lab_provider == []
    await ConversationStore(db).delete_conversation(conversation.id)
