"""KB preview owns SSE capacity, named frames, and its temporary uploads through stream teardown."""

import asyncio
import io
import json

from fastapi import UploadFile
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.knowledge_bases import preview
from agentflow_core.streaming.capacity import try_acquire_sse_slot
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.sse_capacity import install_sse_capacity


@pytest.fixture
def preview_stream(monkeypatch, tmp_path):
    install_sse_capacity(monkeypatch, semaphore=asyncio.Semaphore(1))

    async def save(data, *, suffix, prefix):
        path = tmp_path / f"{prefix}upload{suffix}"
        path.write_bytes(data)
        return str(path)

    monkeypatch.setattr(preview, "save_temp_file", save)

    async def start():
        return await preview.preview_knowledge_base(
            files=[UploadFile(file=io.BytesIO(b"not a spreadsheet"), filename="bad.xlsx")],
            chunk_size=800,
            overlap_percentage=0.15,
            chunk_overlap=None,
            chunking_strategy=None,
            enable_llm_enrichment=False,
            kb_metadata=None,
            max_files=3,
            max_chunks_per_file=5,
            stream=True,
            current_user=authenticated_principal_fixture(
                user_id=canonical_test_user_id("preview-stream"), email="preview@example.com", tenant_name="preview"
            ),
        )

    return start


def _frame(frame):
    lines = frame.splitlines()
    name = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
    data = json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data: ")))
    return name, data


async def _assert_capacity_released():
    lease = await try_acquire_sse_slot()
    assert lease is not None
    lease.release()


async def test_preview_stream_names_frames_and_releases_capacity_and_files(preview_stream, tmp_path):
    response = await preview_stream()
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-cache"
    assert await try_acquire_sse_slot() is None
    frames = [frame async for frame in response.body_iterator]
    assert frames[0] == "retry: 5000\n\n"
    events = [_frame(frame) for frame in frames[1:] if frame != ": heartbeat\n\n"]
    assert [name for name, _ in events] == ["header", "file", "suggestions", "done"]
    assert [data["type"] for _, data in events] == [name for name, _ in events]
    assert [data["seq"] for _, data in events] == [0, 1, 2, 3]
    assert events[1][1]["original_name"] == "bad.xlsx"
    assert events[1][1]["chunks"] == []
    assert events[3][1]["metrics"] == {"total_files_sampled": 1, "total_sampled_chunks": 0}
    assert any("bad.xlsx" in warning for warning in events[3][1]["warnings"])
    assert list(tmp_path.iterdir()) == []
    await _assert_capacity_released()


async def test_preview_capacity_rejection_cleans_materialized_files(preview_stream, tmp_path):
    lease = await try_acquire_sse_slot()
    assert lease is not None
    try:
        with pytest.raises(ApiError) as error:
            await preview_stream()
        assert error.value.status_code == 503
        assert error.value.headers == {"Retry-After": "1"}
        assert list(tmp_path.iterdir()) == []
    finally:
        lease.release()


@pytest.mark.parametrize("started", [False, True])
async def test_preview_disconnect_cleans_uploads_and_releases_capacity(preview_stream, tmp_path, started):
    response = await preview_stream()
    stream = response.body_iterator
    assert await anext(stream) == "retry: 5000\n\n"
    if started:
        name, _ = _frame(await anext(stream))
        assert name == "header"
    await stream.aclose()
    assert list(tmp_path.iterdir()) == []
    await _assert_capacity_released()


async def test_preview_failure_emits_named_shared_error_and_cleans_uploads(preview_stream, monkeypatch, tmp_path):
    def fail(_path):
        raise RuntimeError("preview failure")

    monkeypatch.setattr(preview, "get_document_type_from_extension", fail)
    response = await preview_stream()
    frames = [frame async for frame in response.body_iterator]
    events = [_frame(frame) for frame in frames[1:] if frame != ": heartbeat\n\n"]
    assert [name for name, _ in events] == ["header", "error"]
    error = events[-1][1]
    assert error["type"] == "error"
    assert error["seq"] == 1
    assert error["content"]["code"] == "internal_error"
    assert "preview failure" not in frames[-1]
    assert list(tmp_path.iterdir()) == []
    await _assert_capacity_released()
