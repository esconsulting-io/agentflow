"""Inspection must deliver authorized pixels, without persisting base64 or reading other turns' images."""

import asyncio
import copy
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from framework.vision import tool_images as media


def tool_image(file_id, caption="Satellite view · 17 Oct 2026"):
    return {
        "role": "tool",
        "content": json.dumps({"type": "tool_images", "images": [{"file_id": file_id, "caption": caption}]}),
    }


@pytest.mark.asyncio
async def test_inspection_sends_only_two_newest_distinct_images_without_changing_history(monkeypatch):
    old, first, newest = [str(uuid4()) for _ in range(3)]
    metadata = {"conversation_id": "conv_visual", "source": "artifact_image", "file_size": 100, "file_type": ".png"}
    pixels = "data:image/png;base64,aW1hZ2U="
    load = AsyncMock(return_value={"metadata": metadata, "vision_image": {"url": pixels}})
    monkeypatch.setattr(media, "get_attachment_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(media, "get_attachment_content", load)
    messages = [
        {"role": "user", "content": "Inspect the satellite image"},
        tool_image(old),
        tool_image(first),
        tool_image(newest),
        tool_image(newest),
    ]
    before = copy.deepcopy(messages)
    result = await media.with_tool_images(
        messages, model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual"
    )
    assert result[-1]["content"][1] == {"type": "image_url", "image_url": {"url": pixels, "detail": "high"}}
    assert "17 Oct 2026" in result[-1]["content"][0]["text"]
    assert messages == before
    assert "base64" not in json.dumps(messages)
    assert [call.args[0] for call in load.await_args_list] == [newest, first]
    assert len(result[-1]["content"]) == 3
    for call in load.await_args_list:
        assert call.kwargs == {"tenant": "tenant", "metadata": metadata, "include_vision_image": True}


@pytest.mark.asyncio
async def test_new_user_turn_does_not_automatically_resend_previous_inspection(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(media, "get_attachment_metadata", fetch)
    messages = [
        tool_image(str(uuid4())),
        {"role": "assistant", "content": "Inspected."},
        {"role": "user", "content": "Hello"},
    ]
    assert (
        await media.with_tool_images(messages, model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual")
        == messages
    )
    fetch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "other-conversation",
        "unrequested-upload",
        "oversize",
        "missing-pixels",
        "empty-pixels",
        "unready-image",
        "metadata-failure",
        "read-failure",
    ],
)
async def test_inaccessible_or_unloadable_inspection_is_explicit_and_never_sent_to_model(monkeypatch, reason):
    metadata = {"conversation_id": "conv_visual", "source": "artifact_image", "file_size": 100, "file_type": ".png"}
    if reason == "other-conversation":
        metadata["conversation_id"] = "conv_other"
    if reason == "unrequested-upload":
        metadata["source"] = "user_upload"
    if reason == "oversize":
        metadata["file_size"] = 5_000_001
    fetch = AsyncMock(return_value=metadata)
    if reason == "metadata-failure":
        fetch.side_effect = RuntimeError("Private storage diagnostic")
    monkeypatch.setattr(media, "get_attachment_metadata", fetch)
    content = None
    if reason in {"empty-pixels", "unready-image"}:
        content = {"metadata": metadata, "vision_image": {}}
        if reason == "unready-image":
            metadata.update(
                file_id="file-unready",
                original_name="map.png",
                processing_status="unavailable",
                processing_error="Image is too large for vision processing.",
                content_preview_truncated=False,
            )
            content["content"] = {"text": "", "structured": None, "summary": metadata["processing_error"]}
            content["vision_image"] = {"url": "data:image/png;base64,aW1hZ2U="}
    load = AsyncMock(return_value=content)
    if reason == "read-failure":
        load.side_effect = OSError("Private object-store diagnostic")
    monkeypatch.setattr(media, "get_attachment_content", load)
    result = await media.with_tool_images(
        [tool_image(str(uuid4()))], model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual"
    )
    assert isinstance(result[-1]["content"], str)
    assert result[-1]["content"].startswith("Visual inspection ")
    assert "Private" not in json.dumps(result)
    assert "image_url" not in json.dumps(result)
    if reason not in {"missing-pixels", "empty-pixels", "unready-image", "read-failure"}:
        load.assert_not_called()


@pytest.mark.asyncio
async def test_nonvision_model_gets_explicit_notice_without_reading_images(monkeypatch):
    monkeypatch.setattr(media, "supports_vision", lambda _model: False)
    fetch = AsyncMock()
    monkeypatch.setattr(media, "get_attachment_metadata", fetch)
    result = await media.with_tool_images(
        [tool_image(str(uuid4()))], model="text-model", tenant="tenant", conversation_id="conv_visual"
    )
    assert "selected model cannot receive images" in result[-1]["content"]
    fetch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", [{}, {"images": None}, {"images": []}, {"images": [{"file_id": "bad", "caption": "Map"}]}]
)
async def test_malformed_inspection_is_explicit_and_a_fresh_capture_can_recover(monkeypatch, invalid):
    metadata = {"conversation_id": "conv_visual", "source": "artifact_image", "file_size": 100, "file_type": ".png"}
    fetch = AsyncMock(return_value=metadata)
    pixels = "data:image/png;base64,aW1hZ2U="
    load = AsyncMock(return_value={"metadata": metadata, "vision_image": {"url": pixels}})
    monkeypatch.setattr(media, "get_attachment_metadata", fetch)
    monkeypatch.setattr(media, "get_attachment_content", load)
    messages = [
        {"role": "user", "content": "Inspect"},
        {"role": "tool", "content": json.dumps({"type": "tool_images", **invalid})},
    ]
    before = copy.deepcopy(messages)
    failed = await media.with_tool_images(
        messages, model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual"
    )
    assert failed[-1]["content"].startswith("Visual inspection failed:")
    assert "invalid image references" in failed[-1]["content"]
    fetch.assert_not_awaited()
    load.assert_not_awaited()
    assert messages == before

    fresh = str(uuid4())
    recovered = await media.with_tool_images(
        [*messages, tool_image(fresh)], model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual"
    )
    assert recovered[-1]["content"][1] == {"type": "image_url", "image_url": {"url": pixels, "detail": "high"}}
    assert "invalid image references" in recovered[-1]["content"][0]["text"]
    fetch.assert_awaited_once_with(fresh, tenant="tenant")
    assert messages == before


async def test_inspection_storage_cancellation_propagates(monkeypatch):
    metadata = {"conversation_id": "conv_visual", "source": "artifact_image", "file_size": 100, "file_type": ".png"}
    monkeypatch.setattr(media, "get_attachment_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(media, "get_attachment_content", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await media.with_tool_images(
            [tool_image(str(uuid4()))], model="openai/gpt-5.4", tenant="tenant", conversation_id="conv_visual"
        )
