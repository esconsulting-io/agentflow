"""PDF preflight gets its own budget and retains capture files until its child exits."""

import asyncio
from io import BytesIO
from pathlib import Path
import signal
import sys
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from agentflow_core.document_parsing import native_parser
from agentflow_core.document_parsing.image_text_policy import ImageTextExtractionError, PdfRegionImageTextConfig
from agentflow_core.knowledge.sources import pdf
from agentflow_core.knowledge.sources.image_text import ImageTextResult
from tests.fixtures.pdf_documents import Page, Picture, Text, build_pdf

pytestmark = [pytest.mark.asyncio]


async def test_pdf_capture_can_finish_after_the_general_parser_budget(tmp_path, monkeypatch):
    source = tmp_path / "guide.pdf"
    image = BytesIO()
    Image.new("RGB", (32, 24), "blue").save(image, "PNG")
    source.write_bytes(
        build_pdf([Page([Text((10, 120), "Native fact"), Picture((10, 10, 100, 90), image.getvalue())])])
    )
    wait_for = asyncio.wait_for
    spawn = asyncio.create_subprocess_exec
    cpu_limits = []

    async def record_spawn(*args, **kwargs):
        cpu_limits.append(int(args[4]))
        return await spawn(*args, **kwargs)

    pending_capture = True

    async def elapsed_capture(awaitable, *, timeout):
        nonlocal pending_capture
        is_capture, pending_capture = pending_capture, False
        # Advance the operation past both general parser budgets without sleeping.
        # A valid preflight must still return its exact capture for transcription.
        if is_capture and timeout <= 121:
            task = asyncio.ensure_future(awaitable)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise TimeoutError
        return await wait_for(awaitable, timeout=10)

    transcribe = AsyncMock(return_value=ImageTextResult("Visible fact", "a" * 64, "usage"))
    monkeypatch.setattr(native_parser.asyncio, "create_subprocess_exec", record_spawn)
    monkeypatch.setattr(native_parser.asyncio, "wait_for", elapsed_capture)
    monkeypatch.setattr(pdf, "transcribe_document_image", transcribe)
    text, metadata = await pdf.read_pdf(
        str(source), image_text=PdfRegionImageTextConfig(model="fixture"), tenant_id="fixture"
    )
    assert "Native fact" in text and "Visible fact" in text
    assert metadata["page_count"] == 1
    assert len(metadata["image_text"]["regions"]) == 1
    assert transcribe.await_count == 1
    assert cpu_limits == [600]


@pytest.mark.parametrize("stop", ["timeout", "cancellation"])
async def test_stopped_pdf_capture_reaps_child_before_removing_capture(tmp_path, monkeypatch, stop):
    source = tmp_path / "guide.pdf"
    source.write_bytes(b"fixture replaced at the process boundary")
    spawn = asyncio.create_subprocess_exec
    wait_for = asyncio.wait_for
    started = asyncio.Event()
    blocked = asyncio.Event()
    children, captures, reaped_with_capture = [], [], []

    async def blocked_parser(*args, **kwargs):
        child = await spawn(sys.executable, "-c", "import signal; signal.pause()", **kwargs)
        wait = child.wait

        async def wait_with_owned_capture():
            assert len(captures) == 1 and captures[0].exists()
            result = await wait()
            assert captures[0].exists()
            reaped_with_capture.append(child.returncode)
            return result

        child.wait = wait_with_owned_capture
        children.append(child)
        return child

    async def wait_until_stopped(awaitable, *, timeout):
        task = asyncio.ensure_future(awaitable)
        started.set()
        try:
            await blocked.wait()
            raise TimeoutError
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    temporary_file = pdf.tempfile.NamedTemporaryFile

    def track_capture(*args, **kwargs):
        capture = temporary_file(*args, **kwargs)
        captures.append(Path(capture.name))
        return capture

    monkeypatch.setattr(native_parser.asyncio, "create_subprocess_exec", blocked_parser)
    monkeypatch.setattr(native_parser.asyncio, "wait_for", wait_until_stopped)
    monkeypatch.setattr(pdf.tempfile, "NamedTemporaryFile", track_capture)
    transcribe = AsyncMock()
    monkeypatch.setattr(pdf, "transcribe_document_image", transcribe)
    task = asyncio.create_task(
        pdf.read_pdf(str(source), image_text=PdfRegionImageTextConfig(model="fixture"), tenant_id="fixture")
    )
    try:
        await wait_for(started.wait(), timeout=5)
        if stop == "timeout":
            blocked.set()
        else:
            task.cancel()
        with pytest.raises(ImageTextExtractionError if stop == "timeout" else asyncio.CancelledError) as stopped:
            await wait_for(task, timeout=5)
        if stop == "timeout":
            assert str(stopped.value) == (
                "PDF image capture exceeded its time limit; split the document or retry processing"
            )
        assert len(children) == 1 and children[0].returncode == -signal.SIGKILL
        assert reaped_with_capture == [-signal.SIGKILL]
        assert not captures[0].exists()
        transcribe.assert_not_awaited()
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
            await asyncio.subprocess.Process.wait(child)
