"""Keep generation previews tied to the saved image without creating orphan artifacts."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.bundled.tools.internal import generate_image as images
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context


@pytest.fixture
def generation(monkeypatch):
    provider = AsyncMock(
        return_value=SimpleNamespace(
            data=b"png", extension="png", content_type="image/png", width=1536, height=1024, model="demo"
        )
    )
    create = AsyncMock(side_effect=lambda **args: SimpleNamespace(id=args["artifact_id"], **args))
    monkeypatch.setattr(images, "resolve_image_generation_model", AsyncMock(return_value="demo"))
    monkeypatch.setattr(images, "generate_image_bytes", provider)
    monkeypatch.setattr(images, "ingest_bytes", AsyncMock(return_value={"file_id": "file_demo", "name": "demo.png"}))
    monkeypatch.setattr(images.ArtifactService, "create_artifact", create)
    runtime = build_tool_runtime_context(
        call_id="call_image",
        conversation_id="conv_image",
        message_id="msg_image",
        tenant_id="test",
        user_id="user",
        agent_id="agent",
    )
    return provider, create, runtime


@pytest.mark.asyncio
async def test_image_tool_streams_one_identity_through_attachment_and_reference(generation):
    provider, create, runtime = generation
    stream = images.generate_image.get().run(
        input={"prompt": "Lake", "title": "Lake", "size": "1536x1024"}, runtime=runtime
    )
    release = asyncio.Event()

    async def wait_for_image(**kwargs):
        await asyncio.wait_for(release.wait(), timeout=3)
        return provider.return_value

    provider.side_effect = wait_for_image
    pending = None
    async for event in stream:
        if event.type == EventType.DELTA:
            pending = event.content
            break
    release.set()
    assert pending is not None
    create.assert_not_awaited()
    assert pending["state"]["stream_status"] == "executing"
    assert pending["content"] == {"title": "Lake", "aspect_ratio": "3:2"}
    events = [event async for event in stream]
    (ready,) = [
        event.content
        for event in events
        if event.type == EventType.DELTA and event.content.get("type") == "artifact_result_delta"
    ]
    result = next(event.content["result"] for event in events if event.type == EventType.END)
    assert ready["artifact_id"] == pending["artifact_id"] == create.await_args.kwargs["artifact_id"]
    assert ready["state"]["stream_status"] == "complete"
    assert ready["content"]["image_file_id"] == "file_demo"
    assert result["display"] == f'<artifact ref="{pending["artifact_id"]}" />'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"), [(OperationCancelled("call_image"), "cancelled"), (RuntimeError("failure"), "error")]
)
async def test_image_preview_stops_without_saving_on_failure(generation, failure, status):
    provider, create, runtime = generation
    provider.side_effect = failure
    stream = images.generate_image(prompt="Lake", title="Lake", aspect_ratio="9:16", runtime=runtime)
    pending = await anext(stream)
    assert pending["content"]["aspect_ratio"] == "9:16"
    terminal = await anext(stream)
    assert terminal["artifact_id"] == pending["artifact_id"]
    assert terminal["state"]["stream_status"] == status
    with pytest.raises(type(failure)):
        await anext(stream)
    create.assert_not_awaited()
