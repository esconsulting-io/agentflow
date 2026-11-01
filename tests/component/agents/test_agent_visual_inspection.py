"""Prove the real Agent.chat boundary sends tool-requested pixels to its current model."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from framework.agents import _prompt_mixin
from framework.agents.agent import Agent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import ExecutionContext
from framework.vision import tool_images as media

pytestmark = [pytest.mark.component, pytest.mark.regression]


async def test_agent_chat_projects_inspection_image_into_provider_messages(monkeypatch):
    async def stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(delta=SimpleNamespace(content="Visible image", reasoning_content=None, tool_calls=None))
            ],
            model="openai/gpt-5.4",
        )

    service = LiteLLMService(enable_cost_tracking=False)
    request = AsyncMock(return_value=stream())
    monkeypatch.setattr(service, "create_response", request)
    metadata = {"conversation_id": "conv_pixels", "source": "artifact_image", "file_size": 30, "file_type": ".png"}
    pixels = "data:image/png;base64,cGl4ZWxz"
    monkeypatch.setattr(media, "get_attachment_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(
        media, "get_attachment_content", AsyncMock(return_value={"metadata": metadata, "vision_image": {"url": pixels}})
    )
    agent = Agent(
        name="InspectionBoundary",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 1.0},
        enable_reflection=False,
        max_turns=1,
    )
    viewer_id = str(uuid4())
    lookup = AsyncMock(
        return_value={
            "targets": [{"artifact_id": "art_map", "component_id": "map", "kind": "Map"}],
            "token_hash": "never-expose-viewer-credentials",
        }
    )
    monkeypatch.setattr(_prompt_mixin, "get_viewer", lookup)
    context = ExecutionContext(
        call_id="vision-call",
        root_call_id="vision-call",
        conversation_id="conv_pixels",
        tenant_id="test",
        user_id="owner",
    )
    prepared = await agent._prepare_request_context(
        RuntimeContext(
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            interactive_client=True,
            artifact_viewer_id=viewer_id,
            prepared_runtime_prompt_block_names=["prepared"],
        ),
        context,
    )
    assert not any(
        block.startswith("<artifact_view>") for block in prepared.for_child_agent().user_prompt_reminder_blocks
    )
    messages = [
        {"role": "assistant", "content": "The previous panel was closed."},
        {"role": "user", "content": "Inspect the map"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "capture", "type": "function", "function": {"name": "interact_artifact", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "capture",
            "name": "interact_artifact",
            "content": json.dumps(
                {"type": "tool_images", "images": [{"file_id": str(uuid4()), "caption": "Regional map"}]}
            ),
        },
    ]
    async for _event, _payload in agent.chat(
        messages=messages,
        context=context,
        request_context=prepared,
        tools=[],
        system_messages=[],
    ):
        pass
    sent = request.await_args.kwargs["messages"]
    assert sent[-1]["role"] == "user"
    assert sent[-1]["content"][1] == {"type": "image_url", "image_url": {"url": pixels, "detail": "high"}}
    assert sent[-2]["tool_call_id"] == "capture"
    assert "base64" not in json.dumps(messages)
    lookup.assert_awaited_once_with("test", "owner", viewer_id, "conv_pixels")
    projected = json.dumps(sent)
    assert "<artifact_view>" in projected and "art_map" in projected
    assert "never-expose-viewer-credentials" not in projected
    assert "<artifact_view>" not in json.dumps(messages)
