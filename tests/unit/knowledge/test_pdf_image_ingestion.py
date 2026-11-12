"""Image-only and mixed PDF facts must become page-scoped evidence, never partial successes."""

import asyncio
import base64
import errno
import hashlib
from io import BytesIO
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw, PngImagePlugin
from pydantic import ValidationError
import pymupdf
import pytest

from framework.knowledge.chunking import ChunkingOverrides
from framework.knowledge.sources.file import FileKnowledgeSource, extract_file_bytes
from framework.knowledge.sources.image_text import (
    ImageTextConfig,
    PdfDetailRegionImageTextConfig,
    PdfPageImageTextConfig,
    PdfRegionImageTextConfig,
    PdfTableRegionImageTextConfig,
    file_image_text_config,
)
from framework.services import ServiceRegistry

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

IMAGE_TEXT = "Control | Requirement\nGV.SC-10 | Plan activities after the supplier relationship ends."


@pytest.fixture(autouse=True)
def actual_pdf_parser(monkeypatch):
    monkeypatch.setitem(sys.modules, "fitz", pymupdf)


def _pdf(path: Path, *, image_pages: int, mixed: bool = False) -> None:
    image = Image.new("RGB", (900, 500), "white")
    ImageDraw.Draw(image).text((30, 30), IMAGE_TEXT, fill="black", font_size=30)
    buffer = BytesIO()
    image.save(buffer, "PNG")
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((36, 36), "Native procurement overview; retained verbatim.")
        for index in range(image_pages):
            page = document.new_page()
            if mixed and index == 0:
                page.insert_text((36, 36), "Native supplier section heading")
            page.insert_image(pymupdf.Rect(36, 80, 560, 440), stream=buffer.getvalue())
        document.save(path)


def _model(monkeypatch, *, content: str = IMAGE_TEXT, finish: str = "stop", refusal=None):
    completion = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content, refusal=refusal))]
    )
    service = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion))
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: service)
    return service


def _source(path: Path, *, policy: ImageTextConfig | None = None) -> FileKnowledgeSource:
    return FileKnowledgeSource(
        paths=[str(path)],
        chunking_overrides=ChunkingOverrides(chunk_size=4000, overlap=0.15),
        image_text=PdfRegionImageTextConfig(model="openai/gpt-5.4-mini") if policy is None else policy,
        tenant_id="contoso",
    )


async def test_pdf_images_are_complete_page_scoped_evidence_and_duplicate_pages_share_one_call(tmp_path, monkeypatch):
    path = tmp_path / "mixed-source.pdf"
    _pdf(path, image_pages=3, mixed=True)
    service = _model(monkeypatch)
    source = _source(path, policy=PdfPageImageTextConfig(model="openai/gpt-5.4-mini"))
    documents = [document async for document in source.load()]

    assert len(documents) == 4
    assert "Native procurement overview; retained verbatim." in documents[0].content
    assert "Native supplier section heading" in documents[1].content
    assert [document.metadata["page_number"] for document in documents] == [1, 2, 3, 4]
    assert len({document.id for document in documents}) == 4
    for document in documents[1:]:
        assert IMAGE_TEXT in document.content
        assert "image_text_page_spans" not in document.metadata
    assert IMAGE_TEXT in source.get_source_document(str(path)).content
    assert service.create_chat_completion.await_count == 2  # Mixed page differs; two scanned pages are identical.
    for call in service.create_chat_completion.await_args_list:
        request = call.kwargs
        assert request["model"] == "openai/gpt-5.4-mini" and request["tenant_id"] == "contoso"
        assert request["allow_model_policy_fallback"] is False and request["require_vision_model"] is True
        assert request["usage_event_key"].startswith("llm_usage_")
        image_url = request["messages"][0]["content"][1]["image_url"]["url"]
        with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as rendered:
            assert rendered.width * rendered.height <= 4_000_000
            assert max(rendered.size) <= 3072
    assert documents[0].metadata["image_text"]["pages"] == []
    receipts = [document.metadata["image_text"]["pages"] for document in documents[1:]]
    assert [[receipt["page_number"] for receipt in page] for page in receipts] == [[2], [3], [4]]
    assert receipts[1][0]["usage_event_key"] == receipts[2][0]["usage_event_key"]


async def test_native_preview_and_existing_policy_do_not_dispatch_image_models(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    preview = await extract_file_bytes(path.read_bytes(), source_name=path.name)
    legacy = FileKnowledgeSource(paths=[str(path)], chunking_overrides=ChunkingOverrides(chunk_size=4000, overlap=0.15))
    documents = [document async for document in legacy.load()]
    assert "Native procurement overview; retained verbatim." in preview
    assert IMAGE_TEXT not in preview
    assert len(documents) == 1 and IMAGE_TEXT not in documents[0].content
    assert service.create_chat_completion.await_count == 0


async def test_page_budget_rejects_the_whole_source_before_any_provider_dispatch(tmp_path, monkeypatch):
    from framework.knowledge.exceptions import IndexingError

    path = tmp_path / "over-budget.pdf"
    _pdf(path, image_pages=2)
    service = _model(monkeypatch)
    with pytest.raises(IndexingError, match="1-page image processing budget"):
        [
            document
            async for document in _source(
                path, policy=PdfPageImageTextConfig(max_pages=1, model="openai/gpt-5.4-mini")
            ).load()
        ]
    assert service.create_chat_completion.await_count == 0


@pytest.mark.parametrize("image_pages", [1, 70])
@pytest.mark.parametrize(
    "policy",
    [
        PdfRegionImageTextConfig(model="openai/gpt-5.4-mini", max_regions=1),
        PdfRegionImageTextConfig(version="pdf-region-v3", model="openai/gpt-5.4-mini", max_regions=1),
        PdfTableRegionImageTextConfig(model="anthropic/claude-sonnet-4-6", max_regions=1),
    ],
)
async def test_region_policy_preserves_every_page_and_bounds_calls_by_distinct_visible_pixels(
    tmp_path, monkeypatch, image_pages, policy
):
    path = tmp_path / "repeated-regions.pdf"
    _pdf(path, image_pages=image_pages, mixed=True)
    service = _model(monkeypatch)
    source = _source(path, policy=policy)
    documents = [document async for document in source.load()]

    assert [document.metadata["page_number"] for document in documents] == list(range(1, image_pages + 2))
    assert "Native supplier section heading" in documents[1].content
    assert service.create_chat_completion.await_count == 1
    assert documents[0].metadata["image_text"]["regions"] == []
    usage_keys = set()
    for number, document in enumerate(documents[1:], 2):
        assert IMAGE_TEXT in document.content
        assert f"page {number}, region 1" in document.content
        receipts = document.metadata["image_text"]["regions"]
        assert len(receipts) == 1 and receipts[0]["page_number"] == number
        usage_keys.add(receipts[0]["usage_event_key"])
    assert len(usage_keys) == 1
    assert source.get_source_document(str(path)).content.count(IMAGE_TEXT) == image_pages


async def test_region_deduplication_preserves_rotated_clipped_and_overlaid_image_appearances(tmp_path, monkeypatch):
    path = tmp_path / "visible-appearances.pdf"
    image = Image.new("RGB", (200, 100), "red")
    ImageDraw.Draw(image).rectangle((100, 0, 199, 99), fill="blue")
    buffer = BytesIO()
    image.save(buffer, "PNG")
    with pymupdf.open() as document:
        for index in range(5):
            page = document.new_page(width=400, height=600)
            bbox = pymupdf.Rect(-100, 200, 100, 300) if index == 4 else pymupdf.Rect(100, 200, 300, 300)
            page.insert_image(bbox, stream=buffer.getvalue())
            page.insert_text((36, 36), f"Native heading {index + 1}")
            if index == 2:
                page.draw_rect(pymupdf.Rect(200, 200, 300, 300), color=None, fill=(1, 1, 1), overlay=True)
            if index == 3:
                page.set_rotation(90)
        document.save(path)
    service = _model(monkeypatch)
    documents = [document async for document in _source(path).load()]
    assert len(documents) == 5
    assert service.create_chat_completion.await_count == 4
    receipts = [document.metadata["image_text"]["regions"][0] for document in documents]
    assert receipts[0]["image_sha256"] == receipts[1]["image_sha256"]
    assert len({receipt["image_sha256"] for receipt in receipts}) == 4
    renders = []
    for call in service.create_chat_completion.await_args_list:
        image_url = call.kwargs["messages"][0]["content"][1]["image_url"]["url"]
        renders.append(Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))))
    original, overlay, rotated, clipped = renders
    assert original.getpixel((original.width // 4, original.height // 2)) == (255, 0, 0)
    assert original.getpixel((3 * original.width // 4, original.height // 2)) == (0, 0, 255)
    assert overlay.getpixel((3 * overlay.width // 4, overlay.height // 2)) == (255, 255, 255)
    assert rotated.height > rotated.width
    assert rotated.getpixel((rotated.width // 2, rotated.height // 4)) == (255, 0, 0)
    assert rotated.getpixel((rotated.width // 2, 3 * rotated.height // 4)) == (0, 0, 255)
    assert clipped.getpixel((clipped.width // 2, clipped.height // 2)) == (0, 0, 255)
    assert all(render.width * render.height <= 4_000_000 and max(render.size) <= 3072 for render in renders)


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize(
    ("policy", "prompt_sha256"),
    [
        (
            PdfRegionImageTextConfig(version="pdf-region-v3", model="openai/gpt-5.4-mini"),
            "16a1c67e886939f7a830764ee123580bf55e43755ed3bfcfe12ff9fafe966adf",
        ),
        (
            PdfTableRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"),
            "e085f58a43996e5aea4e85e4e1ed5656b7f4fd16380c46c2a5e4a6a3f1ec53d4",
        ),
        (
            PdfDetailRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"),
            "da82f8802e794b130cd7339a47c2654045edd8713a1a785255d6c694a629d511",
        ),
    ],
)
async def test_context_regions_keep_complete_native_words_at_image_edges_and_preserve_v2(
    tmp_path, monkeypatch, rotation, policy, prompt_sha256
):
    path = tmp_path / "signature-and-name.pdf"
    buffer = BytesIO()
    Image.new("RGB", (200, 100), "white").save(buffer, "PNG")
    bbox = pymupdf.Rect(280, 110, 400, 180)
    with pymupdf.open() as document:
        page = document.new_page(width=450, height=300)
        page.insert_image(bbox, stream=buffer.getvalue(), keep_proportion=False)
        page.insert_text((275, 115), "Marc Benioff", fontsize=14)
        page.insert_text((275, 183), "Chief Executive Officer", fontsize=14)
        words = [pymupdf.Rect(word[:4]) for word in page.get_text("words")]
        page.set_rotation(rotation)
        document.save(path)
    service = _model(monkeypatch, content="Marc Benioff\nChief Executive Officer")
    old = [document async for document in _source(path).load()]
    new = [document async for document in _source(path, policy=policy).load()]
    old_receipt = old[0].metadata["image_text"]["regions"][0]
    new_receipt = new[0].metadata["image_text"]["regions"][0]
    assert old_receipt["bbox"] == tuple(bbox)
    assert all(pymupdf.Rect(new_receipt["bbox"]).contains(word) for word in words)
    assert old_receipt["image_sha256"] != new_receipt["image_sha256"]
    assert new[0].metadata["image_text"]["version"] == policy.version
    assert service.create_chat_completion.await_count == 2
    old_request, new_request = [call.kwargs for call in service.create_chat_completion.await_args_list]
    new_content = new_request["messages"][0]["content"]
    new_prompt = next(part["text"] for part in new_content if part["type"] == "text")
    assert old_request["messages"][0]["content"][0]["text"] != new_prompt
    assert hashlib.sha256(new_prompt.encode()).hexdigest() == prompt_sha256
    assert new_request["model"] == policy.model
    url = next(part["image_url"]["url"] for part in new_content if part["type"] == "image_url")
    with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as rendered:
        assert rendered.width * rendered.height <= 4_000_000 and max(rendered.size) <= 3072
        assert (rendered.height > rendered.width) == (rotation == 90)


async def test_distinct_region_budget_rejects_before_any_provider_call(tmp_path, monkeypatch):
    from framework.knowledge.exceptions import IndexingError

    path = tmp_path / "distinct-images.pdf"
    with pymupdf.open() as document:
        for color in ("red", "green", "blue"):
            page = document.new_page()
            image = Image.new("RGB", (200, 100), color)
            buffer = BytesIO()
            image.save(buffer, "PNG")
            page.insert_image(pymupdf.Rect(36, 80, 560, 440), stream=buffer.getvalue())
        document.save(path)
    service = _model(monkeypatch)
    with pytest.raises(IndexingError, match="2-region image processing budget"):
        [
            document
            async for document in _source(
                path, policy=PdfRegionImageTextConfig(max_regions=2, model="openai/gpt-5.4-mini")
            ).load()
        ]
    assert service.create_chat_completion.await_count == 0


async def test_large_region_provider_payload_stays_within_render_limits(tmp_path, monkeypatch):
    path = tmp_path / "large-region.pdf"
    buffer = BytesIO()
    Image.new("RGB", (200, 100), "blue").save(buffer, "PNG")
    with pymupdf.open() as document:
        page = document.new_page(width=3200, height=2000)
        page.insert_image(page.rect, stream=buffer.getvalue())
        document.save(path)
    service = _model(monkeypatch)
    [document async for document in _source(path).load()]
    request = service.create_chat_completion.await_args.kwargs
    image_url = request["messages"][0]["content"][1]["image_url"]["url"]
    with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as rendered:
        assert rendered.width * rendered.height <= 4_000_000
        assert max(rendered.size) <= 3072
        assert rendered.getpixel((rendered.width // 2, rendered.height // 2)) == (0, 0, 255)


async def test_region_dispatch_uses_the_exact_preflight_render_without_rendering_again(tmp_path, monkeypatch):
    """Unchanged PDFs must not fail when the upstream parser's second render differs."""
    path = tmp_path / "parser-state.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    actual_render = pymupdf.Page.get_pixmap
    captures = []

    def stateful_render(page, *args, **kwargs):
        png = actual_render(page, *args, **kwargs).tobytes("png")
        if captures:
            # Emulate render-state-dependent encoding at the upstream parser seam.
            # The same pixels with another PNG encoding must never be re-admitted.
            with Image.open(BytesIO(png)) as image:
                buffer = BytesIO()
                info = PngImagePlugin.PngInfo()
                info.add_text("render", "second")
                image.save(buffer, "PNG", pnginfo=info)
                png = buffer.getvalue()
        captures.append(png)
        return SimpleNamespace(tobytes=lambda _format: png)

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", stateful_render)
    documents = [document async for document in _source(path).load()]

    assert len(captures) == 1
    request = service.create_chat_completion.await_args.kwargs
    image_url = request["messages"][0]["content"][1]["image_url"]["url"]
    assert base64.b64decode(image_url.split(",", 1)[1]) == captures[0]
    assert IMAGE_TEXT in documents[1].content
    assert documents[1].metadata["image_text"]["regions"][0]["image_sha256"] == hashlib.sha256(captures[0]).hexdigest()


async def test_cancelled_transcription_closes_captured_images_without_emitting_partial_chunks(tmp_path, monkeypatch):
    from framework.knowledge.sources import pdf

    path = tmp_path / "cancelled-source.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    dispatched = asyncio.Event()
    blocked = asyncio.Event()
    captures = []
    temporary_file = pdf.tempfile.TemporaryFile

    def track_capture_file(*args, **kwargs):
        resource = temporary_file(*args, **kwargs)
        captures.append((resource, resource.fileno()))
        return resource

    async def wait_for_cancel(**_kwargs):
        dispatched.set()
        await blocked.wait()

    monkeypatch.setattr(pdf.tempfile, "TemporaryFile", track_capture_file)
    service.create_chat_completion.side_effect = wait_for_cancel
    emitted = []

    async def consume():
        async for document in _source(path).load():
            emitted.append(document)

    task = asyncio.create_task(consume())
    await dispatched.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert emitted == []
    assert len(captures) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(captures[0][1])
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize(
    "policy",
    [
        {"version": "pdf-region-v2", "max_pages": 64},
        {"version": "pdf-page-v1", "max_regions": 64},
        {"version": "pdf-region-v2", "max_regions": "64"},
        {"version": "pdf-region-v3", "max_pages": 64},
        {"version": "pdf-region-v4", "max_regions": 64},
        {"version": "pdf-region-v4", "model": "anthropic/claude-sonnet-4-6", "max_pages": 64},
        {"version": "pdf-region-v5", "max_regions": 64},
        {"version": "pdf-region-v5", "model": "anthropic/claude-sonnet-4-6", "max_pages": 64},
        {"version": "pdf-region-v5", "model": "anthropic/claude-sonnet-4-6", "representation": "other"},
        {"model": "openai/gpt-5.4-mini", "max_regions": 64},
    ],
)
async def test_processing_versions_reject_ambiguous_budget_units(policy):
    with pytest.raises(ValidationError):
        file_image_text_config({"file": {"image_text": policy}})


@pytest.mark.parametrize(
    ("content", "finish", "refusal", "message"),
    [
        (IMAGE_TEXT, "length", None, "did not finish"),
        ("GV.SC-10 [unreadable]", "stop", None, "unreadable"),
        ("", "stop", None, "did not finish"),
        (IMAGE_TEXT, "stop", "refused", "not completed"),
    ],
)
@pytest.mark.parametrize(
    "policy",
    [
        PdfRegionImageTextConfig(model="openai/gpt-5.4-mini"),
        PdfRegionImageTextConfig(version="pdf-region-v3", model="openai/gpt-5.4-mini"),
        PdfTableRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"),
        PdfDetailRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"),
    ],
)
async def test_incomplete_vision_response_cannot_publish_even_native_page_chunks(
    tmp_path, monkeypatch, content, finish, refusal, message, policy
):
    from framework.knowledge.exceptions import IndexingError

    path = tmp_path / "partial-source.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch, content=content, finish=finish, refusal=refusal)
    emitted = []
    with pytest.raises(IndexingError, match=message):
        async for document in _source(path, policy=policy).load():
            emitted.append(document)
    assert emitted == []
    assert service.create_chat_completion.await_count == 1


async def test_provider_failure_is_not_indexed_or_exposed_as_source_text(tmp_path, monkeypatch):
    from framework.knowledge.exceptions import IndexingError

    path = tmp_path / "provider-failure.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    service.create_chat_completion.side_effect = RuntimeError("private provider key=do-not-expose")
    with pytest.raises(IndexingError, match="Image text processing failed; retry processing") as error:
        [document async for document in _source(path).load()]
    assert "do-not-expose" not in str(error.value)


async def test_budget_rejection_keeps_its_operational_error_contract(tmp_path, monkeypatch):
    from framework.llm.litellm_service import BudgetEnforcementUnavailable

    path = tmp_path / "budget-rejection.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    rejection = BudgetEnforcementUnavailable("budget unavailable")
    service.create_chat_completion.side_effect = rejection
    with pytest.raises(BudgetEnforcementUnavailable) as error:
        [document async for document in _source(path).load()]
    assert error.value is rejection
