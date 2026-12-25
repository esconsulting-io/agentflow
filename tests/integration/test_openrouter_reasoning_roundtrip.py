"""Native OpenRouter reasoning survives the funded tool loop and PostgreSQL history, fenced to its model."""

import json
from uuid import uuid4

import httpx
import pytest

from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import chat  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("block_external_provider_http"),
    pytest.mark.prepared_catalog("OPENAI_API_KEY"),
]


@pytest.mark.parametrize(
    "model_name",
    [
        "openrouter/anthropic/claude-sonnet-4.6",
        "openrouter/anthropic/claude-haiku-4.5",
        "openrouter/anthropic/claude-opus-4.8",
    ],
)
async def test_signed_and_encrypted_reasoning_survives_tool_continuation_rebuild_and_model_switch(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
    isolate_tool_registry,
    model_name,
):
    from agentflow_core.tools.discovery import import_tool_modules

    client, agent_id, conversation_id = chat
    db = await get_database()
    effects, requests = [], []
    from agentflow_core.agents import model_stream

    accepted_scopes = []
    actual_scope = model_stream.reasoning_replay_scope

    async def capture_scope(*args, **kwargs):
        scope = await actual_scope(*args, **kwargs)
        if scope.model == model_name:
            accepted_scopes.append(scope)
        return scope

    monkeypatch.setattr(model_stream, "reasoning_replay_scope", capture_scope)
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-openrouter-wire-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-anthropic-wire-key")
    await AgentCatalogStore(db).update_agent(agent_id, {"llm_config": {"model": model_name}})

    async def lookup(query: str) -> dict:
        effects.append(query)
        return {"found": query}

    tool = Tool(
        name="reasoning_probe_" + uuid4().hex[:8],
        description="Local read probe",
        func=lookup,
        auth="service",
        side_effects="none",
    )
    import_tool_modules()
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    await tenant_tools.sync_system_tools_to_db(db)
    row = await ToolService.get_tool_by_name(tool.name)
    assert row is not None
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, row.id)
    expected = [
        {
            "type": "reasoning.text",
            "index": 0,
            "text": "",
            "signature": "signature-zero",
            "format": "anthropic-claude-v1",
        },
        {
            "type": "reasoning.text",
            "index": 1,
            "text": "Read the source.",
            "signature": "signature-one",
            "format": "anthropic-claude-v1",
        },
        {"type": "reasoning.summary", "index": 2, "summary": "Read only.", "format": "anthropic-claude-v1"},
        {
            "type": "reasoning.encrypted",
            "index": 0,
            "id": "encrypted-a",
            "data": "opaque-encrypted-a",
            "format": "anthropic-claude-v1",
        },
        {
            "type": "reasoning.encrypted",
            "index": 0,
            "id": "encrypted-b",
            "data": "opaque-encrypted-b",
            "format": "anthropic-claude-v1",
        },
    ]

    async def transport(request):
        body = json.loads(request.content)
        requests.append(body)
        if request.url.host == "api.anthropic.com":
            assert "opaque-encrypted" not in json.dumps(body) and "signature-zero" not in json.dumps(body)
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg-switched",
                        "model": "claude-sonnet-4-6",
                        "usage": {"input_tokens": 5, "output_tokens": 0},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Switched safely."},
                },
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
                {"type": "message_stop"},
            ]
            return httpx.Response(
                200,
                text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
                headers={"content-type": "text/event-stream"},
            )
        assert body["model"] == model_name.removeprefix("openrouter/")
        if len(requests) > 1:
            assistant = next(m for m in body["messages"] if m.get("tool_calls"))
            assert assistant["reasoning_details"] == expected
            assert "thinking_blocks" not in assistant and "reasoning_provenance" not in assistant
        if len(requests) == 3:
            completed = next(m for m in reversed(body["messages"]) if m.get("role") == "assistant")
            assert not completed.get("tool_calls")
            assert "Round trip done." in json.dumps(completed.get("content"))
            assert "reasoning_details" not in completed  # H persists only nonempty local reasoning artifacts.
        choices = []
        if len(requests) == 1:
            fragments = [
                expected[0],
                expected[1] | {"text": "Read ", "signature": None},
                expected[1] | {"text": "the source.", "signature": None},
                expected[1] | {"text": ""},
                expected[2] | {"summary": "Read "},
                expected[2] | {"summary": "only."},
                *expected[3:],
            ]
            choices.extend(
                {"index": 0, "delta": {"reasoning_details": [detail]}, "finish_reason": None}
                for detail in fragments[:3]
            )
            choices.append(
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-reasoning",
                                "type": "function",
                                "function": {"name": tool.name, "arguments": '{"query":"source"}'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            )
            # The final signature can arrive after the complete tool-argument frame.
            choices.extend(
                {"index": 0, "delta": {"reasoning_details": [detail]}, "finish_reason": None}
                for detail in fragments[3:]
            )
            choices.append({"index": 0, "delta": {}, "finish_reason": "tool_calls"})
        else:
            choices.extend(
                [
                    {
                        "index": 0,
                        "delta": {"content": "Round trip done.", "reasoning_details": []},
                        "finish_reason": None,
                    },
                    {"index": 0, "delta": {}, "finish_reason": "stop"},
                ]
            )
        events = [{"id": f"gen-reasoning-{len(requests)}", "choices": [choice]} for choice in choices]
        events.append(
            {
                "id": f"gen-reasoning-{len(requests)}",
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0001},
            }
        )
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as provider_client:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider_client)
        for text, model in [
            ("Read once.", model_name),
            ("Recall the result.", model_name),
            ("Switch provider.", "anthropic/claude-sonnet-4-6"),
        ]:
            response = await client.post(
                f"/api/v1/agents/{agent_id}/chat",
                json={
                    "message": text,
                    "message_id": str(uuid4()),
                    "conversation_id": conversation_id,
                    "model": model,
                    "stream": False,
                },
            )
            assert response.status_code == 200, response.text
            assert response.json().get("error") is None, response.text
            assert "opaque-encrypted" not in response.text and "signature-zero" not in response.text
    assert effects == ["source"]
    assert len(requests) == 4
    parts = await ConversationService.get_conversation_parts(conversation_id)
    request = next(part for part in parts if part.part_type == "tool_request")
    artifact = request.extra_metadata["reasoning_artifact"]
    assert artifact["thinking_blocks"] == expected
    provenance = artifact["provenance"]
    assert set(provenance) == {"model", "account", "tools_digest"}
    assert provenance["model"] == model_name and isinstance(provenance["account"], str) and provenance["account"]
    assert provenance == {
        "model": accepted_scopes[0].model,
        "account": accepted_scopes[0].provider_account,
        "tools_digest": accepted_scopes[0].tools_digest,
    }
    completed = next(part for part in parts if part.part_type == "agent_text" and part.content == "Round trip done.")
    assert "reasoning_artifact" not in completed.extra_metadata
