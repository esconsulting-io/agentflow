"""A cancelled slide preparation must own its CPU slot until its thread exits."""

import asyncio
import hashlib
import io
from pathlib import Path
import threading
import zipfile

from botocore.exceptions import ClientError
import pytest

from framework.knowledge.sources import slide_deck

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def _event_loop_checkpoint() -> None:
    """Deliver an already-requested cancellation without a wall-clock delay."""
    ready = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(ready.set_result, None)
    await ready


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["package", "native", "ocr"])
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancelled_preparation_retains_slot_until_cpu_work_exits(monkeypatch, stage, cancellations):
    loop = asyncio.get_running_loop()
    import pptx

    from framework.knowledge.sources.pptx import read_powerpoint

    original_presentation = pptx.Presentation
    original = io.BytesIO()
    presentation = original_presentation()
    presentation.slides.add_slide(presentation.slide_layouts[6])
    presentation.save(original)
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    waiting_for_slot = asyncio.Event()
    first_key = "attachments/cancelled.pptx"
    second_key = "attachments/replacement.pptx"
    originals = {first_key: original.getvalue(), second_key: b"replacement synthetic source"}
    hashes = {key: hashlib.sha256(content).hexdigest() for key, content in originals.items()}

    class PreparationSlots(asyncio.Semaphore):
        def __init__(self):
            super().__init__(1)
            self.attempts = 0
            self.released_after_worker_exit = []

        async def acquire(self):
            self.attempts += 1
            if self.attempts == 2:
                waiting_for_slot.set()
            return await super().acquire()

        def release(self):
            self.released_after_worker_exit.append(finished.is_set())
            super().release()

    class Store:
        def __init__(self):
            self.objects = dict(originals)
            self.published = []

        async def download_bytes(self, key, *, max_bytes):
            if key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            content = self.objects[key]
            assert len(content) <= max_bytes
            return content

        async def upload_bytes_if_absent(self, content, key, *, content_type):
            assert content_type == "application/zip"
            self.objects.setdefault(key, content)
            self.published.append(key)
            return True

        async def file_exists(self, key):
            return key in self.objects

    def blocked_cpu_work():
        loop.call_soon_threadsafe(started.set)
        try:
            release.wait()
        finally:
            finished.set()

    def prepare_package(payload, *, max_image_side):
        assert max_image_side == slide_deck.RENDER_WIDTH
        if stage == "package" and payload == originals[first_key]:
            blocked_cpu_work()
        return payload

    def blocking_presentation(path):
        blocked_cpu_work()
        return original_presentation(path)

    if stage == "native":
        monkeypatch.setattr(pptx, "Presentation", blocking_presentation)

    async def read_native(path):
        if stage == "native" and Path(path).read_bytes() == originals[first_key]:
            return await read_powerpoint(path)
        content = "Synthetic slide evidence"
        return content, {"slide_count": 1, "slide_spans": [(1, 0, len(content))]}

    async def convert(_source, directory):
        # The external converter/OCR ownership boundary is replaced; the actual
        # preparation orchestration still writes, publishes and reloads assets.
        return Path(directory) / "rendered.pdf"

    def render_archive(_pdf_path, native, original_key, original_hash):
        if stage == "ocr" and original_key == first_key:
            blocked_cpu_work()
        pdf = b"Synthetic rendered PDF supplied by the converter boundary"
        manifest = slide_deck.DeckManifest(
            original_key=original_key,
            original_sha256=original_hash,
            pdf_sha256=hashlib.sha256(pdf).hexdigest(),
            slides=[slide_deck.SlideEvidence(number=1, native_text=native[0], ocr_text="")],
        )
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("manifest.json", manifest.model_dump_json())
            archive.writestr("slides.pdf", pdf)
        return output.getvalue()

    slots = PreparationSlots()
    store = Store()
    monkeypatch.setattr(slide_deck, "_render_slots", slots)
    monkeypatch.setattr(slide_deck, "get_s3_service", lambda _tenant: store)
    monkeypatch.setattr(slide_deck, "prepare_render_package", prepare_package)
    monkeypatch.setattr(slide_deck, "read_powerpoint", read_native)
    monkeypatch.setattr(slide_deck, "_convert", convert)
    monkeypatch.setattr(slide_deck, "_render_archive", render_archive)
    first = asyncio.create_task(slide_deck.prepare_slide_deck("synthetic", first_key, hashes[first_key]))
    second = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        for _ in range(cancellations):
            first.cancel()
            await _event_loop_checkpoint()
            assert not first.done(), "Cancellation must wait for the owned CPU worker"
            assert slots.released_after_worker_exit == []
        second = asyncio.create_task(slide_deck.prepare_slide_deck("synthetic", second_key, hashes[second_key]))
        await asyncio.wait_for(waiting_for_slot.wait(), timeout=5)
        assert not second.done()
        assert store.published == []
        assert slots.released_after_worker_exit == []

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        replacement = await second
        assert replacement.text == "Synthetic slide evidence"
        assert store.published == [slide_deck.asset_key(second_key, hashes[second_key])]
        assert slots.released_after_worker_exit == [True, True]
    finally:
        release.set()
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
