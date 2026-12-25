"""Cold preparation must publish reusable, original-bound slide evidence."""

import asyncio
import base64
import hashlib
import io
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from xml.etree import ElementTree
import zipfile

from botocore.exceptions import ClientError
from pptx import Presentation
from pptx.util import Inches
import pytest

from agentflow_core.attachments import ingestion
from agentflow_core.context.attached_document import attached_document
from agentflow_core.context_aggregation import build_llm_input_with_context_tags
from agentflow_core.document_parsing import pdf_render, slide_archive
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.source_files import SourceFileInput
from agentflow_core.knowledge.sources import slide_deck
from agentflow_core.knowledge.sources.file import FileKnowledgeSource
from tests.fixtures.pdf_documents import Page, Text, build_pdf

pytestmark = [pytest.mark.asyncio]


class AssetStore:
    def __init__(self, key: str, original: bytes):
        self.objects = {key: original}
        self.writes = []
        self.reads = []

    async def download_bytes(self, key: str, *, max_bytes: int) -> bytes:
        self.reads.append(key)
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        payload = self.objects[key]
        assert len(payload) <= max_bytes
        return payload

    async def upload_bytes_if_absent(
        self, payload: bytes, key: str, *, content_type: str, expected_kb_created_at=None
    ) -> bool:
        assert content_type == "application/zip"
        if key in self.objects:
            return False
        self.objects[key] = payload
        self.writes.append(key)
        return True

    async def file_exists(self, key: str) -> bool:
        return key in self.objects

    async def delete_file(self, key: str) -> None:
        self.objects.pop(key, None)


def write_deck(path: Path, count: int = 2) -> None:
    presentation = Presentation()
    for number in range(1, count + 1):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = f"Native slide evidence {number}"
    presentation.save(path)


@pytest.fixture
def cold_deck(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agentflow_core.knowledge.sources.slide_deck.capture_kb_storage_identity", AsyncMock(return_value=None)
    )
    path = tmp_path / "source.pptx"
    write_deck(path)
    original = path.read_bytes()
    key = "knowledge_bases/review/source.pptx"
    checksum = hashlib.sha256(original).hexdigest()
    store = AssetStore(key, original)
    conversions = []
    monkeypatch.setattr(slide_deck, "get_s3_service", lambda _tenant: store)
    # Use actual child processes at the converter/OCR boundary, preserving the native worker's isolation.
    converted_pdf = build_pdf(
        [Page([Text((30, 50), f"Image-only evidence {number}: control 7391")], (640, 360)) for number in (1, 2)]
    )
    converter_path = tmp_path / "soffice-fixture"
    converter_path.write_text(
        f"#!{sys.executable}\n"
        "import base64,sys\nfrom pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "directory=Path(args[args.index('--outdir')+1])\n"
        "source=Path(args[-1])\n"
        f"(directory/(source.stem+'.pdf')).write_bytes(base64.b64decode({base64.b64encode(converted_pdf).decode()!r}))\n"
    )
    converter_path.chmod(0o700)
    ocr_path = tmp_path / "tesseract-fixture"
    ocr_path.write_text(
        f"#!{sys.executable}\n"
        "import sys\nfrom pathlib import Path\nfrom PIL import Image\n"
        "image,*options=sys.argv[1:]\n"
        "assert options==['stdout','-l','eng','--dpi','150','-c','page_separator=']\n"
        "with Image.open(image) as rendered: assert rendered.size==(1334,750)\n"
        "number=int(Path(image).stem.rsplit('-',1)[1])\n"
        "print(f'Image-only evidence {number}: control 7391')\n"
    )
    ocr_path.chmod(0o700)
    monkeypatch.setattr(
        slide_deck.shutil, "which", lambda name: {"soffice": str(converter_path), "tesseract": str(ocr_path)}.get(name)
    )
    actual_runner = slide_deck.run_native_parser

    async def record_conversion(reader, source_path, **options):
        if reader == "office_convert":
            conversions.append((options["executable"], *options["arguments"]))
        return await actual_runner(reader, source_path, **options)

    monkeypatch.setattr(slide_deck, "run_native_parser", record_conversion)
    return SimpleNamespace(
        path=path, key=key, checksum=checksum, store=store, conversions=conversions, ocr_path=ocr_path
    )


async def test_concurrent_cold_preparation_publishes_one_reusable_original_bound_archive(cold_deck):
    first, second = await asyncio.gather(
        *[
            slide_deck.prepare_slide_deck("review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path))
            for _ in range(2)
        ]
    )
    assert first.checksum == second.checksum
    assert "Native slide evidence 1" in first.manifest.slides[0].native_text
    assert "Image-only evidence 2: control 7391" in first.manifest.slides[1].ocr_text
    assert first.manifest.original_sha256 == cold_deck.checksum
    assert len(cold_deck.conversions) == 1
    assert cold_deck.store.writes == [slide_deck.asset_key(cold_deck.key, cold_deck.checksum)]
    warm = await slide_deck.prepare_slide_deck("review", cold_deck.key, cold_deck.checksum)
    assert warm.checksum == first.checksum
    assert len(cold_deck.conversions) == 1
    images = pdf_render.render_pages(warm.pdf, [1, 2])
    assert all(image.startswith(b"\x89PNG") for image in images)
    assert images[0] != images[1]


async def test_warm_slide_archive_decodes_in_worker_with_exact_evidence_and_identity(cold_deck, monkeypatch):
    pdf = build_pdf([Page([Text((30, 50), "Retained slide evidence")], (640, 360))])
    manifest = slide_archive.DeckManifest(
        original_key=cold_deck.key,
        original_sha256=cold_deck.checksum,
        pdf_sha256=hashlib.sha256(pdf).hexdigest(),
        slides=[
            slide_archive.SlideEvidence(number=1, native_text="Retained native evidence", ocr_text="OCR café 7391")
        ],
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr("manifest.json", manifest.model_dump_json())
        output.writestr("slides.pdf", pdf)
    payload = archive.getvalue()
    cold_deck.store.objects[slide_deck.asset_key(cold_deck.key, cold_deck.checksum)] = payload

    def host_decode_forbidden(*_args, **_kwargs):
        raise AssertionError("A cached slide archive was decoded in the host")

    # The parser worker is a separate interpreter, so only a decode in this (host) process hits the fake.
    monkeypatch.setattr(slide_archive, "decode_archive_payload", host_decode_forbidden)
    spawn = asyncio.create_subprocess_exec
    children = []

    async def record_spawn(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_spawn)
    result = await slide_deck.load_slide_deck("review", cold_deck.key, cold_deck.checksum)
    assert result is not None
    assert result.pdf == pdf
    assert result.manifest == manifest
    assert result.checksum == hashlib.sha256(payload).hexdigest()
    assert len(children) == 1 and children[0].returncode == 0
    # An ordinary stale retained reference must still fail; a read must not rebuild or publish replacements.
    stale_checksum = "0" * 64
    cold_deck.store.objects[slide_deck.asset_key(cold_deck.key, stale_checksum)] = payload
    with pytest.raises(ValueError, match="Slide assets do not match their original or rendered checksum"):
        await slide_deck.load_slide_deck("review", cold_deck.key, stale_checksum)
    assert cold_deck.store.writes == []
    assert cold_deck.conversions == []


async def test_warm_assets_cannot_hide_changed_local_original(cold_deck):
    await slide_deck.prepare_slide_deck("review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path))
    cold_deck.path.write_bytes(b"A different source has replaced these local bytes")
    cold_deck.store.reads.clear()
    with pytest.raises(ValueError, match="retained original checksum"):
        await slide_deck.prepare_slide_deck("review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path))
    assert cold_deck.store.reads == []
    assert len(cold_deck.conversions) == 1


@pytest.mark.parametrize("failure", ["slide_limit", "external_assets", "renderer_unavailable"])
async def test_valid_kb_deck_retains_actionable_preparation_error(cold_deck, monkeypatch, failure):
    if failure == "slide_limit":
        write_deck(cold_deck.path, 201)
        expected = "200"
    elif failure == "external_assets":
        payload = io.BytesIO()
        with zipfile.ZipFile(cold_deck.path) as original, zipfile.ZipFile(payload, "w") as rewritten:
            for info in original.infolist():
                data = original.read(info.filename)
                if info.filename == "ppt/slides/_rels/slide1.xml.rels":
                    tree = ElementTree.fromstring(data)
                    ElementTree.SubElement(
                        tree,
                        "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship",
                        {
                            "Id": "rIdExternalImage",
                            "TargetMode": "External",
                            "Target": "https://example.invalid/image.png",
                            "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image",
                        },
                    )
                    data = ElementTree.tostring(tree)
                rewritten.writestr(info, data)
        cold_deck.path.write_bytes(payload.getvalue())
        expected = "embedded"
    else:
        monkeypatch.setattr(slide_deck.shutil, "which", lambda _name: None)
        expected = None
    payload = cold_deck.path.read_bytes()
    checksum = hashlib.sha256(payload).hexdigest()
    with pytest.raises(SlidePreparationError) as error:
        await slide_deck.prepare_slide_deck("review", cold_deck.key, checksum, file_path=str(cold_deck.path))
    if expected is not None:
        assert expected in str(error.value)
    assert "Upload a valid copy" not in str(error.value)
    source = SourceFileInput(
        document_id=str(uuid4()),
        object_key=cold_deck.key,
        source_file="source.pptx",
        original_filename="source.pptx",
        checksum_sha256=checksum,
    )
    knowledge_source = FileKnowledgeSource(
        paths=[str(cold_deck.path)],
        file_sources={str(cold_deck.path): source},
        tenant_id="review",
        chunking_overrides=ChunkingOverrides(chunk_size=1000, overlap=0.0),
    )
    assert [chunk async for chunk in knowledge_source.load()] == []
    assert knowledge_source.extraction_errors == {"source.pptx": str(error.value)}
    assert cold_deck.store.writes == []
    assert cold_deck.conversions == []


async def test_failed_ocr_publishes_no_slide_evidence(cold_deck):
    cold_deck.ocr_path.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write(\"Failed loading language 'eng'\")\nsys.exit(1)\n"
    )

    with pytest.raises(SlidePreparationError, match="^Slide OCR is unavailable or failed. Contact an administrator.$"):
        await slide_deck.prepare_slide_deck("review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path))

    assert cold_deck.store.writes == []
    assert len(cold_deck.conversions) == 1


async def test_cached_ocr_preview_marks_prompt_partial_without_mutating_stored_metadata(cold_deck, monkeypatch):
    # Publish an actual archive through cold preparation, then grow OCR evidence
    # beyond the preview bound to represent a screenshot-heavy source.
    deck = await slide_deck.prepare_slide_deck(
        "review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path)
    )
    manifest = deck.manifest.model_copy(
        update={
            "slides": [
                slide_archive.SlideEvidence(
                    number=1, native_text="Short native text", ocr_text="a " * 60_000 + "LATE EVIDENCE"
                ),
                deck.manifest.slides[1],
            ]
        }
    )
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("manifest.json", manifest.model_dump_json())
        archive.writestr("slides.pdf", deck.pdf)
    cold_deck.store.objects[slide_deck.asset_key(cold_deck.key, cold_deck.checksum)] = payload.getvalue()
    monkeypatch.setattr(ingestion, "get_s3_service", lambda _tenant: cold_deck.store)
    file_id = str(uuid4())
    metadata = {
        "file_id": file_id,
        "file_type": ".pptx",
        "processing_status": "ready",
        "s3_key": cold_deck.key,
        "original_name": "source.pptx",
        "content_hash": cold_deck.checksum,
        "content_preview_truncated": False,
        "processing_error": None,
    }
    result = await ingestion.get_attachment_content(file_id, tenant="review", metadata=metadata)
    assert result["metadata"]["content_preview_truncated"] is True
    assert metadata["content_preview_truncated"] is False
    assert "LATE EVIDENCE" not in result["content"]["text"]
    context = build_llm_input_with_context_tags(
        message="What did the slide show?", attachments=[attached_document(result)]
    )
    assert 'status="partial"' in context.llm_input
    assert "Read the complete original with read_attachment(file_id=&lt;this UUID&gt;)" in context.llm_input


async def test_replacing_original_at_same_key_cannot_reuse_prior_visuals(cold_deck):
    first = await slide_deck.prepare_slide_deck(
        "review", cold_deck.key, cold_deck.checksum, file_path=str(cold_deck.path)
    )
    replacement = Presentation(cold_deck.path)
    replacement.slides[0].shapes[0].text = "Updated source evidence"
    replacement.save(cold_deck.path)
    original = cold_deck.path.read_bytes()
    updated_sha = hashlib.sha256(original).hexdigest()
    cold_deck.store.objects[cold_deck.key] = original
    second = await slide_deck.prepare_slide_deck("review", cold_deck.key, updated_sha, file_path=str(cold_deck.path))
    assert "Updated source evidence" in second.manifest.slides[0].native_text
    assert "Updated source evidence" not in first.manifest.slides[0].native_text
    assert second.manifest.original_sha256 == updated_sha
    assert len(cold_deck.conversions) == 2
    assert cold_deck.store.writes == [
        slide_deck.asset_key(cold_deck.key, sha) for sha in (cold_deck.checksum, updated_sha)
    ]
    assert (await slide_deck.load_slide_deck("review", cold_deck.key, updated_sha)).checksum == second.checksum
