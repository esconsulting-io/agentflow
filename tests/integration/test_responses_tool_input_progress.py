"""Real tool input progress stays content-free and never admits writes from an aborted model response."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.mark.parametrize("terminal", ["completed", "incomplete", "failed", "eof"])
async def test_sse_input_counts_and_done_keep_interleaved_write_calls_behind_response_completion(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
    isolate_tool_registry,
    terminal,  # noqa: F811
):
    from agentflow_core.tools.discovery import import_tool_modules

    client, agent_id, conversation_id = chat
    db = await get_database()
    effects = []
    response_completed = False

    async def effect(message: str) -> dict[str, str]:
        effects.append(message)
        assert response_completed, "A write body cannot start on arguments.done alone"
        return {"status": "local harmless sink accepted"}

    tool = Tool(
        name="input_probe_" + uuid4().hex[:8],
        description="Harmless local effect sink",
        func=effect,
        auth="service",
        side_effects="once",
        show_in_timeline=terminal != "failed",
    )
    import_tool_modules()
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    await tenant_tools.sync_system_tools_to_db(db)
    row = await ToolService.get_tool_by_name(tool.name)
    assert row is not None
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, row.id)
    identities = [(3, "provider_item_a", "call_input_a"), (7, "provider_item_b", "call_input_b")]
    secret_inputs = ["café sk-proj-secret-never-in-progress", "second private input"]
    arguments = [json.dumps({"message": value}, ensure_ascii=False, separators=(",", ":")) for value in secret_inputs]

    async def provider(**kwargs):
        async def chunks():
            nonlocal response_completed
            response = SimpleNamespace(
                id="resp_" + uuid4().hex,
                status="in_progress",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            if any(item.get("type") == "function_call_output" for item in kwargs["input"]):
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Probe finished.")
                response.status = "completed"
                yield SimpleNamespace(type="response.completed", response=response)
                return
            assert tool.name in {entry["name"] for entry in kwargs["tools"]}
            for index, item_id, call_id in identities:
                yield SimpleNamespace(
                    type="response.output_item.added",
                    output_index=index,
                    item={
                        "type": "function_call",
                        "id": item_id,
                        "call_id": call_id,
                        "name": tool.name,
                        "arguments": "",
                    },
                )
                yield SimpleNamespace(
                    type="response.function_call_arguments.delta",
                    output_index=index,
                    item_id=item_id,
                    delta='{"message":',
                )
            for (index, item_id, _), value in reversed(list(zip(identities, arguments, strict=True))):
                yield SimpleNamespace(
                    type="response.function_call_arguments.done", output_index=index, item_id=item_id, arguments=value
                )
                assert effects == []
            if terminal == "eof":
                return
            response.status = terminal
            response_completed = terminal == "completed"
            yield SimpleNamespace(type="response." + terminal, response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    response = await client.post(
        f"/api/v1/agents/{agent_id}/chat",
        json={
            "message": "Run the local probes.",
            "message_id": "up_" + uuid4().hex,
            "conversation_id": conversation_id,
            "stream": True,
        },
    )
    assert response.status_code == 200, response.text
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    progress = [
        frame
        for frame in frames
        if isinstance(frame.get("content"), dict) and frame["content"].get("phase") == "preparing_input"
    ]
    assert progress
    assert all(frame["metadata"]["show_in_timeline"] is (terminal != "failed") for frame in progress)
    for (index, _, call_id), value in zip(identities, arguments, strict=True):
        own = [frame for frame in progress if frame["call_id"] == call_id]
        assert own and all(frame["parent_call_id"] == frame["root_call_id"] for frame in own)
        assert all(frame["content"]["input_index"] == index for frame in own)
        assert own[-1]["content"]["input_bytes"] == len(value.encode("utf-8"))
        assert own[-1]["content"]["arguments_complete"] is True
        assert [frame["seq"] for frame in own] == sorted({frame["seq"] for frame in own})
        assert not any(secret in json.dumps(own, ensure_ascii=False) for secret in secret_inputs)
    parts = await ConversationService.get_conversation_parts(conversation_id)
    if terminal == "completed":
        assert sorted(effects) == sorted(secret_inputs)
        assert len([part for part in parts if part.part_type == "tool_request" and part.tool_name == tool.name]) == 2
    else:
        assert effects == []
        assert not [part for part in parts if part.part_type == "tool_request" and part.tool_name == tool.name]
        aborted = [
            frame
            for frame in frames
            if isinstance(frame.get("content"), dict) and frame["content"].get("phase") == "input_aborted"
        ]
        assert {frame["call_id"] for frame in aborted} == {item[2] for item in identities}
        assert all(
            frame["metadata"]["execution_status"] == "failed" and frame["metadata"]["terminal_outcome"] == "incomplete"
            for frame in aborted
        )
