"""Artifact inspection captures reach the model through the shared dispatch-time image projection."""

import asyncio
import base64
import copy
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from PIL import Image
import pytest

from framework.vision import file_views

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_METADATA = {
    "conversation_id": "conv_visual",
    "source": "artifact_image",
    "file_size": 100,
    "file_type": ".png",
    "s3_key": "attachments/universal/conv_visual/capture.png",
}


def tool_image(file_id, caption="Satellite view · 17 Oct 2026"):
    return {
        "role": "tool",
        "content": json.dumps({"type": "tool_images", "images": [{"file_id": file_id, "caption": caption}]}),
    }


@pytest.fixture
def storage(monkeypatch, tmp_path):
    """Serve each download as a fresh PNG file, as the S3 service does, and record the keys read."""
    downloads = []

    async def download_file(key):
        downloads.append(key)
        path = tmp_path / f"{uuid4().hex}.png"
        Image.new("RGB", (8, 8), (0, 90, 200)).save(path, format="PNG")
        return str(path)

    metadata = AsyncMock(return_value=dict(_METADATA))
    monkeypatch.setattr(file_views, "get_tenant_id", lambda: "tenant")
    monkeypatch.setattr(file_views, "get_attachment_metadata", metadata)
    monkeypatch.setattr(file_views, "get_s3_service", lambda _tenant: SimpleNamespace(download_file=download_file))
    return SimpleNamespace(downloads=downloads, metadata=metadata)


async def _project(messages, model="openai/gpt-5.4"):
    return await file_views.append_view_images(messages, model=model, conversation_id="conv_visual")


def _image_parts(result):
    return [part for part in result[-1]["content"] if part["type"] == "image_url"]


@pytest.mark.asyncio
async def test_inspection_sends_only_two_newest_distinct_images_without_changing_history(storage):
    old, first, newest = [str(uuid4()) for _ in range(3)]
    messages = [
        {"role": "user", "content": "Inspect the satellite image"},
        tool_image(old),
        tool_image(first),
        tool_image(newest),
        tool_image(newest),
    ]
    before = copy.deepcopy(messages)
    result = await _project(messages)
    images = _image_parts(result)
    assert len(images) == file_views.MAX_ARTIFACT_IMAGES == 2
    assert all(part["image_url"]["detail"] == "high" for part in images)
    assert Image.open(io.BytesIO(base64.b64decode(images[0]["image_url"]["url"].split(",")[1]))).size == (8, 8)
    assert "17 Oct 2026" in json.dumps(result[-1]["content"], ensure_ascii=False)
    assert messages == before
    assert "base64" not in json.dumps(messages)
    assert [call.args[0] for call in storage.metadata.await_args_list] == [newest, first]
    assert "1 older artifact inspection captures from this turn are not re-sent" in json.dumps(result[-1]["content"])


@pytest.mark.asyncio
async def test_new_user_turn_does_not_automatically_resend_previous_inspection(storage):
    messages = [
        tool_image(str(uuid4())),
        {"role": "assistant", "content": "Inspected."},
        {"role": "user", "content": "Hello"},
    ]
    assert await _project(messages) == messages
    storage.metadata.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "other-conversation",
        "unrequested-upload",
        "oversize",
        "missing",
        "metadata-failure",
        "read-failure",
        "bad-pixels",
    ],
)
async def test_inaccessible_or_unloadable_inspection_is_explicit_and_never_sent_to_model(
    storage, monkeypatch, tmp_path, reason
):
    metadata = dict(_METADATA)
    if reason == "other-conversation":
        metadata["conversation_id"] = "conv_other"
    if reason == "unrequested-upload":
        metadata["source"] = "user_upload"
    if reason == "oversize":
        metadata["file_size"] = 5_000_001
    storage.metadata.return_value = None if reason == "missing" else metadata
    if reason == "metadata-failure":
        storage.metadata.side_effect = RuntimeError("Private storage diagnostic")

    async def failing_download(_key):
        if reason == "read-failure":
            raise OSError("Private object-store diagnostic")
        path = tmp_path / "broken.png"
        path.write_bytes(b"not an image")
        return str(path)

    if reason in {"read-failure", "bad-pixels"}:
        monkeypatch.setattr(
            file_views, "get_s3_service", lambda _tenant: SimpleNamespace(download_file=failing_download)
        )
    result = await _project([{"role": "user", "content": "Inspect"}, tool_image(str(uuid4()))])
    texts = [part["text"] for part in result[-1]["content"] if part["type"] == "text"]
    assert any(text.startswith("Visual inspection ") for text in texts)
    assert "Private" not in json.dumps(result)
    assert _image_parts(result) == []
    if reason in {"other-conversation", "unrequested-upload", "oversize", "missing"}:
        assert storage.downloads == []


@pytest.mark.asyncio
async def test_nonvision_model_gets_explicit_notice_without_reading_images(storage):
    result = await _project([tool_image(str(uuid4()))], model="text-only-test")
    assert "does not support vision" in result[-1]["content"]
    assert "do not claim to have viewed" in result[-1]["content"]
    storage.metadata.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", [{}, {"images": None}, {"images": []}, {"images": [{"file_id": "bad", "caption": "Map"}]}]
)
async def test_malformed_inspection_is_explicit_and_a_fresh_capture_can_recover(storage, invalid):
    messages = [
        {"role": "user", "content": "Inspect"},
        {"role": "tool", "content": json.dumps({"type": "tool_images", **invalid})},
    ]
    before = copy.deepcopy(messages)
    failed = await _project(messages)
    assert "invalid image references" in json.dumps(failed[-1]["content"])
    assert _image_parts(failed) == []
    storage.metadata.assert_not_awaited()
    assert messages == before

    fresh = str(uuid4())
    recovered = await _project([*messages, tool_image(fresh)])
    assert len(_image_parts(recovered)) == 1
    assert "invalid image references" in json.dumps(recovered[-1]["content"])
    storage.metadata.assert_awaited_once_with(fresh, tenant="tenant")
    assert messages == before


@pytest.mark.asyncio
async def test_inspection_storage_cancellation_propagates(storage, monkeypatch):
    async def cancelled(_key):
        raise asyncio.CancelledError

    monkeypatch.setattr(file_views, "get_s3_service", lambda _tenant: SimpleNamespace(download_file=cancelled))
    with pytest.raises(asyncio.CancelledError):
        await _project([tool_image(str(uuid4()))])
