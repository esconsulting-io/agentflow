"""Image-only and mixed PDF facts must become page-scoped evidence, never partial successes."""

import asyncio
import base64
import errno
import hashlib
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import RectangleObject
import pytest

from agentflow_core.document_parsing.image_text_policy import (
    ImageTextConfig,
    PdfDetailRegionImageTextConfig,
    PdfPageImageTextConfig,
    PdfRegionImageTextConfig,
    PdfTableRegionImageTextConfig,
    detail_image_views,
)
from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.source_files import SourceFileInput
from agentflow_core.knowledge.sources import file as file_source, image_text as image_text_source, pdf as pdf_source
from agentflow_core.knowledge.sources.file import FileKnowledgeSource, extract_file_bytes
from agentflow_core.knowledge.sources.image_text import file_image_text_config
from agentflow_core.knowledge_errors import IndexingError
from agentflow_core.utils import pdf_pages
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.pdf_documents import Fill, Page, Picture, Text, build_pdf, word_boxes

pytestmark = [pytest.mark.asyncio]

IMAGE_TEXT = "Control | Requirement\nGV.SC-10 | Plan activities after the supplier relationship ends."


# A full-width scan: rendered at 300 DPI it is a ~2,200 x 1,500 pixel provider payload.
SCAN_BOX = (36, 80, 560, 440)
# The same picture placed small (~500 x 280 pixels): page-count cases render it once per page.
COMPACT_SCAN_BOX = (36, 80, 156, 146)


def _pdf(path: Path, *, image_pages: int, mixed: bool = False, box=SCAN_BOX) -> None:
    image = Image.new("RGB", (900, 500), "white")
    ImageDraw.Draw(image).text((30, 30), IMAGE_TEXT, fill="black", font_size=30)
    buffer = BytesIO()
    image.save(buffer, "PNG")
    pages = [Page([Text((36, 36), "Native procurement overview; retained verbatim.")])]
    for index in range(image_pages):
        heading = [Text((36, 36), "Native supplier section heading")] if mixed and index == 0 else []
        pages.append(Page([*heading, Picture(box, buffer.getvalue())]))
    path.write_bytes(build_pdf(pages))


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


def _detail_views_in_process(monkeypatch) -> None:
    """Prepare detail views with the worker's own function, without one parser process per region.

    Budget cases transcribe hundreds of distinct regions; the isolated ``image_detail`` worker is
    exercised by every other detail-policy case in this module.
    """
    run_native_parser_bytes = image_text_source.run_native_parser_bytes

    async def run(reader, payload, **options):
        if reader != "image_detail":
            return await run_native_parser_bytes(reader, payload, **options)
        return detail_image_views(payload)

    monkeypatch.setattr(image_text_source, "run_native_parser_bytes", run)


@pytest.fixture(scope="module")
def region_budget_pdfs(tmp_path_factory):
    root = tmp_path_factory.mktemp("region-budgets")
    paths = {}
    for region_count in (322, 513):
        pages = []
        for index in range(330 if region_count == 322 else region_count):
            items: list = [Text((10, 120), f"Native requirement {index}", size=8)]
            if index < region_count:
                image = Image.new("RGB", (120, 60), (index % 256, index // 256 * 100, 17))
                ImageDraw.Draw(image).text((5, 5), f"Region {index}", font_size=12, fill="white")
                buffer = BytesIO()
                image.save(buffer, "PNG")
                items.append(Picture((20, 20, 140, 80), buffer.getvalue()))
            pages.append(Page(items, size=(160, 140)))
        path = root / f"{region_count}-regions.pdf"
        path.write_bytes(build_pdf(pages))
        paths[region_count] = path
    return paths


@pytest.mark.parametrize(
    "policy_type", [PdfRegionImageTextConfig, PdfTableRegionImageTextConfig, PdfDetailRegionImageTextConfig]
)
@pytest.mark.parametrize("region_count", [322, 513])
async def test_default_region_budget_accepts_large_guides_but_rejects_before_spending_above_cap(
    region_budget_pdfs, monkeypatch, policy_type, region_count
):
    path = region_budget_pdfs[region_count]
    service = _model(monkeypatch)
    _detail_views_in_process(monkeypatch)
    source = _source(path, policy=policy_type(model="openai/gpt-5.4-mini"))
    if region_count == 513:
        with pytest.raises(IndexingError, match="512-region image processing budget"):
            _ = [document async for document in source.load()]
        assert service.create_chat_completion.await_count == 0
    else:
        documents = [document async for document in source.load()]
        assert [document.metadata["page_number"] for document in documents] == list(range(1, 331))
        assert service.create_chat_completion.await_count == 322
        assert sum(len(document.metadata["image_text"]["regions"]) for document in documents) == 322
        assert all(IMAGE_TEXT in document.content for document in documents[:322])


async def test_managed_pdf_budget_failure_records_and_logs_the_safe_reason(region_budget_pdfs, monkeypatch, caplog):
    path = region_budget_pdfs[322]
    service = _model(monkeypatch)
    source = FileKnowledgeSource(
        paths=[str(path)],
        file_sources={str(path): SourceFileInput(document_id="guide", object_key="guide.pdf", source_file="guide.pdf")},
        chunking_overrides=ChunkingOverrides(chunk_size=4000, overlap=0.15),
        image_text=PdfRegionImageTextConfig(model="openai/gpt-5.4-mini", max_regions=2),
        tenant_id="tenant-a",
    )
    target = file_source.logger.logger
    target.addHandler(caplog.handler)
    try:
        assert [document async for document in source.load()] == []
    finally:
        target.removeHandler(caplog.handler)
    reason = "The file exceeds its 2-region image processing budget; split the document"
    assert source.extraction_errors == {"guide.pdf": reason}
    record = next(record for record in caplog.records if record.message == "Knowledge-base source extraction failed")
    assert record.data == {
        "source_file": "guide.pdf",
        "error_type": "ImageTextExtractionError",
        "error_message": reason,
    }
    assert service.create_chat_completion.await_count == 0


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
    from agentflow_core.knowledge_errors import IndexingError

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
    _pdf(path, image_pages=image_pages, mixed=True, box=COMPACT_SCAN_BOX)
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
    pages = []
    for index in range(5):
        bbox = (-100, 200, 100, 300) if index == 4 else (100, 200, 300, 300)
        items = [Picture(bbox, buffer.getvalue()), Text((36, 36), f"Native heading {index + 1}")]
        if index == 2:
            items.append(Fill((200, 200, 300, 300), (1, 1, 1)))
        pages.append(Page(items, size=(400, 600), rotation=90 if index == 3 else 0))
    path.write_bytes(build_pdf(pages))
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


async def test_region_receipt_and_render_use_the_visible_crop_box_and_page_rotation(tmp_path, monkeypatch):
    path = tmp_path / "cropped-rotated.pdf"
    image = Image.new("RGB", (200, 100), "red")
    ImageDraw.Draw(image).rectangle((100, 0, 199, 99), fill="blue")
    buffer = BytesIO()
    image.save(buffer, "PNG")
    # MediaBox 600x800 with the image at (150, 260)-(350, 360) from its top-left corner.
    writer = PdfWriter(
        clone_from=BytesIO(build_pdf([Page([Picture((150, 260, 350, 360), buffer.getvalue())], size=(600, 800))]))
    )
    writer.pages[0].cropbox = RectangleObject((50, 60, 550, 760))
    writer.pages[0].rotate(90)
    with path.open("wb") as output:
        writer.write(output)
    service = _model(monkeypatch)

    documents = [document async for document in _source(path).load()]

    receipt = documents[0].metadata["image_text"]["regions"][0]
    # Unrotated coordinates measured from the CropBox's top-left corner.
    assert receipt["bbox"] == (100.0, 220.0, 300.0, 320.0)
    image_url = service.create_chat_completion.await_args.kwargs["messages"][0]["content"][1]["image_url"]["url"]
    with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as rendered:
        # A 100x200pt rotated region at 300 DPI covers every touched device pixel.
        assert rendered.size == (417, 834)
        assert rendered.getpixel((208, 200)) == (255, 0, 0)
        assert rendered.getpixel((208, 634)) == (0, 0, 255)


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
    bbox = (280.0, 110.0, 400.0, 180.0)
    texts = [Text((275, 115), "Marc Benioff", size=14), Text((275, 183), "Chief Executive Officer", size=14)]
    words = [word for text in texts for word in word_boxes(text)]
    path.write_bytes(
        build_pdf([Page([Picture(bbox, buffer.getvalue(), keep_proportion=False), *texts], (450, 300), rotation)])
    )
    service = _model(monkeypatch, content="Marc Benioff\nChief Executive Officer")
    old = [document async for document in _source(path).load()]
    new = [document async for document in _source(path, policy=policy).load()]
    old_receipt = old[0].metadata["image_text"]["regions"][0]
    new_receipt = new[0].metadata["image_text"]["regions"][0]
    assert old_receipt["bbox"] == bbox
    x0, y0, x1, y1 = new_receipt["bbox"]
    assert all(x0 <= left and y0 <= top and right <= x1 and bottom <= y1 for left, top, right, bottom in words)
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
    from agentflow_core.knowledge_errors import IndexingError

    path = tmp_path / "distinct-images.pdf"
    pages = []
    for color in ("red", "green", "blue"):
        buffer = BytesIO()
        Image.new("RGB", (200, 100), color).save(buffer, "PNG")
        pages.append(Page([Picture((36, 80, 560, 440), buffer.getvalue())]))
    path.write_bytes(build_pdf(pages))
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
    path.write_bytes(build_pdf([Page([Picture((0, 0, 3200, 2000), buffer.getvalue())], size=(3200, 2000))]))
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
    from agentflow_core.knowledge.sources import pdf

    actual_preflight = pdf.run_native_parser
    captures = []

    async def capture_preflight(reader, source_path, **options):
        assert reader == "pdf_preflight", "Image was rendered again after native preflight"
        result = await actual_preflight(reader, source_path, **options)
        region = result["image_regions"][0]
        with open(options["image_output_path"], "rb") as captured:
            captured.seek(region["image_offset"])
            captures.append(captured.read(region["image_length"]))
        return result

    def forbidden_host_render(*_args, **_kwargs):
        pytest.fail("Native rendering ran in the host after preflight")

    monkeypatch.setattr(pdf, "run_native_parser", capture_preflight)
    monkeypatch.setattr(pdf_pages, "render_png", forbidden_host_render)
    documents = [document async for document in _source(path).load()]

    assert len(captures) == 1
    request = service.create_chat_completion.await_args.kwargs
    image_url = request["messages"][0]["content"][1]["image_url"]["url"]
    assert base64.b64decode(image_url.split(",", 1)[1]) == captures[0]
    assert IMAGE_TEXT in documents[1].content
    assert documents[1].metadata["image_text"]["regions"][0]["image_sha256"] == hashlib.sha256(captures[0]).hexdigest()


async def test_cancelled_transcription_closes_captured_images_without_emitting_partial_chunks(tmp_path, monkeypatch):
    from agentflow_core.knowledge.sources import pdf

    path = tmp_path / "cancelled-source.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    dispatched = asyncio.Event()
    blocked = asyncio.Event()
    captures = []
    temporary_file = pdf.tempfile.NamedTemporaryFile

    def track_capture_file(*args, **kwargs):
        resource = temporary_file(*args, **kwargs)
        captures.append((resource, resource.fileno()))
        return resource

    async def wait_for_cancel(**_kwargs):
        dispatched.set()
        await blocked.wait()

    monkeypatch.setattr(pdf.tempfile, "NamedTemporaryFile", track_capture_file)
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
        ("", "stop", None, "did not finish"),
        (" \n\t", "stop", None, "did not finish"),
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
    from agentflow_core.knowledge_errors import IndexingError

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
    from agentflow_core.knowledge_errors import IndexingError

    path = tmp_path / "provider-failure.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    service.create_chat_completion.side_effect = RuntimeError("private provider key=do-not-expose")
    with pytest.raises(IndexingError, match="Image text processing failed; retry processing") as error:
        [document async for document in _source(path).load()]
    assert "do-not-expose" not in str(error.value)


async def test_budget_rejection_keeps_its_operational_error_contract(tmp_path, monkeypatch):
    from agentflow_core.llm.litellm_service import BudgetEnforcementUnavailable

    path = tmp_path / "budget-rejection.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)
    rejection = BudgetEnforcementUnavailable("budget unavailable")
    service.create_chat_completion.side_effect = rejection
    with pytest.raises(BudgetEnforcementUnavailable) as error:
        [document async for document in _source(path).load()]
    assert error.value is rejection


REGION_POLICY = PdfRegionImageTextConfig(model="openai/gpt-5.4-mini")
PAGE_POLICY = PdfPageImageTextConfig(model="openai/gpt-5.4-mini")
CLEAN_TEXT = "Control GV.SC-11 | Review supplier incident response."
UNREADABLE_TEXT = "Control GV.SC-10 | Plan activities after the [unreadable] relationship ends."
PARTLY_UNREADABLE_WARNING = "Knowledge-base source has partly unreadable images"


def _distinct_image_pdf(path: Path, *, images: int) -> None:
    """One page per image, every image visibly different so no two share a transcription."""
    pages = []
    for index in range(images):
        image = Image.new("RGB", (120, 60), (index % 256, 0, 17))
        ImageDraw.Draw(image).text((5, 5), f"Region {index}", font_size=12, fill="white")
        buffer = BytesIO()
        image.save(buffer, "PNG")
        pages.append(
            Page(
                [Text((10, 20), f"Native requirement {index}"), Picture((20, 40, 140, 100), buffer.getvalue())],
                size=(160, 140),
            )
        )
    path.write_bytes(build_pdf(pages))


def _completion(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content, refusal=None))]
    )


def _managed_source(path: Path, policy: ImageTextConfig) -> FileKnowledgeSource:
    return FileKnowledgeSource(
        paths=[str(path)],
        file_sources={str(path): SourceFileInput(document_id="guide", object_key="guide.pdf", source_file="guide.pdf")},
        chunking_overrides=ChunkingOverrides(chunk_size=4000, overlap=0.15),
        image_text=policy,
        tenant_id="contoso",
    )


@pytest.fixture
def partly_unreadable_warnings(caplog):
    return lambda: [record for record in caplog.records if record.message == PARTLY_UNREADABLE_WARNING]


@pytest.mark.parametrize("policy", [REGION_POLICY, PAGE_POLICY], ids=["region", "page"])
@pytest.mark.parametrize(
    "unreadable_reply",
    [
        "Plan activities after the Te[unreadable] relationship ends.",
        "[unreadable]",
        "Plan activities after the [UNREADABLE] relationship ends.",
        "    if [unreadable]:\n        keep_readable_text()",
    ],
    ids=["mid-word", "marker-only", "upper-case", "indented"],
)
async def test_partly_unreadable_image_is_indexed_flagged_and_does_not_fail_the_file(
    tmp_path, monkeypatch, policy, unreadable_reply
):
    path = tmp_path / "partly-unreadable.pdf"
    _distinct_image_pdf(path, images=2)
    service = _model(monkeypatch)
    service.create_chat_completion.side_effect = [_completion(unreadable_reply), _completion(CLEAN_TEXT)]

    documents = [document async for document in _source(path, policy=policy).load()]

    assert service.create_chat_completion.await_count == 2
    assert [document.metadata["page_number"] for document in documents] == [1, 2]
    assert unreadable_reply in documents[0].content  # kept verbatim, marker included
    assert CLEAN_TEXT in documents[1].content
    key = "regions" if policy is REGION_POLICY else "pages"
    (flagged,), (clean,) = (document.metadata["image_text"][key] for document in documents)
    assert flagged["partly_unreadable"] is True and flagged["page_number"] == 1
    assert "partly_unreadable" not in clean and clean["page_number"] == 2
    if key == "regions":
        assert flagged["region_number"] == 1 and clean["region_number"] == 1


async def test_corrupt_capture_still_fails_the_file_even_when_the_reply_would_have_been_flagged(tmp_path, monkeypatch):
    path = tmp_path / "corrupt-capture.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch, content=UNREADABLE_TEXT)
    run_with_timeout = pdf_source.run_with_timeout

    async def read_back_with_one_flipped_byte(function, *args, **kwargs):
        result = await run_with_timeout(function, *args, **kwargs)
        if function.__name__ != "read_captured_image":
            return result
        return bytes([result[0] ^ 1]) + result[1:]

    monkeypatch.setattr(pdf_source, "run_with_timeout", read_back_with_one_flipped_byte)

    with pytest.raises(IndexingError, match="captured PDF image is corrupt"):
        [document async for document in _source(path, policy=REGION_POLICY).load()]
    assert service.create_chat_completion.await_count == 0


@pytest.mark.parametrize(
    ("policy", "kind", "images", "unreadable_calls", "expected"),
    [
        pytest.param(
            REGION_POLICY,
            "distinct",
            3,
            {1},
            {
                "partly_unreadable_image_count": 1,
                "distinct_image_count": 3,
                "locations": [{"page_number": 2, "region_number": 1}],
            },
            id="one-of-three",
        ),
        pytest.param(
            PAGE_POLICY,
            "distinct",
            3,
            {1},
            {"partly_unreadable_image_count": 1, "distinct_image_count": 3, "locations": [{"page_number": 2}]},
            id="whole-page-has-no-region",
        ),
        pytest.param(
            REGION_POLICY,
            "identical",
            2,
            {0},
            {
                "partly_unreadable_image_count": 1,
                "distinct_image_count": 1,
                "locations": [{"page_number": 2, "region_number": 1}, {"page_number": 3, "region_number": 1}],
            },
            id="repeated-image-counts-once-and-lists-both-places",
        ),
        pytest.param(
            REGION_POLICY,
            "distinct",
            51,
            set(range(51)),
            {
                "partly_unreadable_image_count": 51,
                "distinct_image_count": 51,
                "locations": [{"page_number": page, "region_number": 1} for page in range(1, 51)],
            },
            id="locations-capped-at-50-counts-stay-exact",
        ),
    ],
)
async def test_one_warning_per_file_names_the_source_counts_and_bounded_locations(
    tmp_path, monkeypatch, partly_unreadable_warnings, policy, kind, images, unreadable_calls, expected
):
    path = tmp_path / "guide.pdf"
    if kind == "identical":
        _pdf(path, image_pages=images)  # One native page, then the same image on every later page.
    else:
        _distinct_image_pdf(path, images=images)
    calls = images if kind == "distinct" else 1
    service = _model(monkeypatch)
    service.create_chat_completion.side_effect = [
        _completion(UNREADABLE_TEXT if index in unreadable_calls else CLEAN_TEXT) for index in range(calls)
    ]

    documents = [document async for document in _managed_source(path, policy).load()]

    assert len(documents) == (images + 1 if kind == "identical" else images)
    assert service.create_chat_completion.await_count == calls
    assert [record.data for record in partly_unreadable_warnings()] == [{"source_file": "guide.pdf", **expected}]


async def test_a_pdf_without_partly_unreadable_images_has_no_flag_and_no_warning(
    tmp_path, monkeypatch, partly_unreadable_warnings
):
    path = tmp_path / "clean.pdf"
    _pdf(path, image_pages=1)
    service = _model(monkeypatch)

    documents = [document async for document in _managed_source(path, REGION_POLICY).load()]

    assert service.create_chat_completion.await_count == 1 and IMAGE_TEXT in documents[1].content
    receipts = [receipt for document in documents for receipt in document.metadata["image_text"]["regions"]]
    assert receipts and all("partly_unreadable" not in receipt for receipt in receipts)
    assert partly_unreadable_warnings() == []
