"""A native Bedrock Converse chat turn continues after the model calls a tool with no arguments.

ConverseStream opens a tool call with ``contentBlockStart.start.toolUse`` (``toolUseId`` and ``name``, no input) and
streams its input only as ``contentBlockDelta.delta.toolUse.input`` string fragments
(https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ConverseStream.html,
https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ToolUseBlockDelta.html). An argument-less call
therefore streams no input bytes: either one empty fragment or none at all.
"""

import json
from uuid import uuid4

import httpx
from httpx import AsyncClient
import pytest

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.bedrock_events import bedrock_event_frame
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_agent_portability import _create, portable_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]

_USAGE = {"usage": {"inputTokens": 10, "outputTokens": 3, "totalTokens": 13}, "metrics": {"latencyMs": 1}}


def _stream(events):
    return httpx.Response(
        200,
        headers={"content-type": "application/vnd.amazon.eventstream"},
        content=b"".join(bedrock_event_frame(name, payload) for name, payload in events),
    )


@pytest.mark.parametrize(
    "input_fragments",
    [pytest.param([""], id="one-empty-fragment"), pytest.param([], id="no-fragment")],
)
@pytest.mark.usefixtures("block_external_provider_http")
async def test_a_tool_call_without_arguments_is_answered_and_the_turn_replies(
    portable_api,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
    input_fragments,
):
    client, owner, _actor, db = portable_api
    monkeypatch.setenv("AWS_REGION_NAME", "us-east-1")
    monkeypatch.setattr(
        "agentflow_core.tenant_models.model_settings.platform_aws_credentials_available", lambda _region: True
    )
    monkeypatch.setattr(
        "agentflow_core.tenant_models.tenant_llm_service.resolve_platform_bedrock_identity",
        lambda region: {
            "auth_mode": "aws_default_chain",
            "aws_region": region,
            "aws_account_id": "111111111111",
            "aws_principal_arn": "arn:aws:sts::111111111111:assumed-role/agentflow/empty-tool-input",
            "aws_principal_user_id": "role-id:empty-tool-input",
            "aws_access_key_id": "AKIATESTEMPTYTOOLINPUT",
            "aws_secret_access_key": "test-only-placeholder",
        },
    )
    attachments = await ToolService.get_tool_by_name("search_attachments")
    agent = await _create(
        client, llm_config={"model": "bedrock/anthropic.claude-sonnet-5-5"}, tool_ids=[attachments.id]
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, title="Empty tool input", agent_id=agent["id"]
    )
    captured = []

    def transport(request):
        body = json.loads(request.content)
        captured.append(body)
        if not any("toolResult" in block for block in body["messages"][-1]["content"]):
            return _stream(
                [
                    ("messageStart", {"role": "assistant"}),
                    (
                        "contentBlockStart",
                        {
                            "contentBlockIndex": 0,
                            "start": {"toolUse": {"toolUseId": "tooluse_attachments", "name": "search_attachments"}},
                        },
                    ),
                    *(
                        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolUse": {"input": fragment}}})
                        for fragment in input_fragments
                    ),
                    ("contentBlockStop", {"contentBlockIndex": 0}),
                    ("messageStop", {"stopReason": "tool_use"}),
                    ("metadata", _USAGE),
                ]
            )
        return _stream(
            [
                ("messageStart", {"role": "assistant"}),
                ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Attachments checked."}}),
                ("contentBlockStop", {"contentBlockIndex": 0}),
                ("messageStop", {"stopReason": "end_turn"}),
                ("metadata", _USAGE),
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
        block["toolUse"]
        for message in captured[1]["messages"]
        if message["role"] == "assistant"
        for block in message["content"]
        if "toolUse" in block
    )
    assert call == {"toolUseId": "tooluse_attachments", "name": "search_attachments", "input": {}}
    parts = await ConversationService.get_conversation_parts(conversation.id)
    request = next(part for part in parts if part.part_type == "tool_request")
    assert (request.tool_name, request.status, request.input_data) == ("search_attachments", "completed", {})
    assert any(part.part_type == "agent_text" and part.content == "Attachments checked." for part in parts)
    assert fake_lab_provider == []
    await ConversationStore(db).delete_conversation(conversation.id)
