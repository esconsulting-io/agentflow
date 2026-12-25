"""Prove the real Agent.chat boundary sends tool-requested pixels to its current model."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from PIL import Image
import pytest

from agentflow_core import file_views
from agentflow_core.agents import _prompt_mixin
from agentflow_core.agents.agent import Agent
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.executable import ExecutionContext
from tests.fixtures.agent_chat import model_turn_inputs
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources  # noqa: F401


@pytest.mark.usefixtures("no_prompt_block_sources")
async def test_agent_chat_projects_inspection_image_into_provider_messages(monkeypatch, tmp_path):
    async def stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(delta=SimpleNamespace(content="Visible image", reasoning_content=None, tool_calls=None))
            ],
            model="openai/gpt-5.4",
        )

    service = LiteLLMService()
    request = AsyncMock(return_value=stream())
    monkeypatch.setattr(service, "create_response", request)
    metadata = {
        "conversation_id": "conv_pixels",
        "source": "artifact_image",
        "file_size": 30,
        "file_type": ".png",
        "s3_key": "attachments/universal/conv_pixels/capture.png",
    }

    async def download_file(_key):
        path = tmp_path / f"{uuid4().hex}.png"
        Image.new("RGB", (4, 4), (10, 20, 30)).save(path, format="PNG")
        return str(path)

    monkeypatch.setattr(file_views, "get_tenant_id", lambda: "test")
    monkeypatch.setattr(file_views, "get_attachment_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(file_views, "get_s3_service", lambda _tenant: SimpleNamespace(download_file=download_file))
    agent = Agent(
        name="InspectionBoundary",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 1.0},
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
    prepared = await agent.prepare_request_context(
        RuntimeContext(
            memory_enabled=True,
            memory_policy=MemoryPolicy(),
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
        **model_turn_inputs(
            agent, messages=messages, context=context, request_context=prepared, tools=[], system_messages=[]
        )
    ):
        pass
    sent = request.await_args.kwargs["messages"]
    assert sent[-1]["role"] == "user"
    images = [part for part in sent[-1]["content"] if part["type"] == "image_url"]
    assert len(images) == 1 and images[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert sent[-2]["tool_call_id"] == "capture"
    assert "base64" not in json.dumps(messages)
    lookup.assert_awaited_once_with("test", "owner", viewer_id, "conv_pixels")
    projected = json.dumps(sent)
    assert "<artifact_view>" in projected and "art_map" in projected
    assert "never-expose-viewer-credentials" not in projected
    assert "<artifact_view>" not in json.dumps(messages)
