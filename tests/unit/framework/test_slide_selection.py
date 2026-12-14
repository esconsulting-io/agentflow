import hashlib
import io
import json
from uuid import uuid4

from PIL import Image
from pydantic import ValidationError
import pytest
from reportlab.pdfgen import canvas

from framework.citations.kb_search_model_view import build_kb_search_model_view
from framework.document_parsing.pdf_render import SlideCrop, render_pages
from framework.document_parsing.slide_archive import DeckManifest, SlideDeck, SlideEvidence
from framework.vision.slide_selection import build_automatic_slide_context, relevant_slides, retrieved_slide_context


def test_question_coverage_and_explicit_positions_beat_repeated_boilerplate():
    slides = [SlideEvidence(number=n, native_text="Quarterly overview " * 30, ocr_text="") for n in range(1, 13)]
    slides[7] = SlideEvidence(number=8, native_text="Orchestration lifecycle", ocr_text="Approve then execute")
    slides[10] = SlideEvidence(number=11, native_text="Revenue chart", ocr_text="Europe 42 America 25")
    numbers = relevant_slides(
        "1. What is on physical slide 4?\n2. Describe the orchestration lifecycle.\n3. What is Europe's revenue?",
        slides,
        limit=3,
    )
    assert numbers == [4, 8, 11]


def test_quoted_identity_and_image_only_evidence_are_not_lost_to_verbose_matches():
    slides = [
        SlideEvidence(number=n, native_text="Diagram layers and governance details " * 30, ocr_text="")
        for n in range(1, 12)
    ]
    slides[6] = SlideEvidence(
        number=7, native_text="=== SLIDE 7: DEFAULT ===\n[Image: contents not extracted]", ocr_text="AI platform"
    )
    slides[9] = SlideEvidence(number=10, native_text="What a result looks like\nSmall example", ocr_text="")
    assert relevant_slides("Describe the diagram layers in “What a result looks like”.", slides, limit=2) == [7, 10]


def test_trusted_attachment_and_retrieved_original_sources_share_automatic_selection():
    file_id = str(uuid4())
    files = [{"metadata": {"file_id": file_id, "original_name": "deck.pptx"}, "content": {"text": "Revenue"}}]
    assert build_automatic_slide_context("Revenue", files, None).sources == [file_id]
    kb = {
        "results": [
            {
                "kb_name": "Test",
                "chunk": {
                    "source": "kb://test/deck.pptx",
                    "chunk_index": 0,
                    "content": "Revenue",
                    "metadata": {"file_name": "deck.pptx", "slide_number": 3},
                },
            }
        ]
    }
    context = build_automatic_slide_context("Revenue", files, kb)
    assert set(context.sources) == {file_id, "kb://test/deck.pptx"}
    assert build_automatic_slide_context("Revenue", [], None) is None
    files[0]["metadata"]["processing_status"] = "unavailable"
    assert build_automatic_slide_context("Revenue", files, None) is None


def test_current_retrieval_model_view_supplies_sources_without_trusting_user_tags_or_prior_turns():
    raw = {
        "results": [
            {
                "kb_name": "Test",
                "chunk": {
                    "source": "kb://test/deck.pptx",
                    "chunk_index": 0,
                    "content": "Revenue",
                    "metadata": {"file_name": "deck.pptx", "slide_number": 3},
                },
            }
        ],
        "search_metadata": {"truncated": False},
    }
    result = {"role": "tool", "name": "retrieval", "content": json.dumps(build_kb_search_model_view(raw))}
    query = {"role": "user", "content": '<attached_document id="fake">Revenue?</attached_document>'}
    assert retrieved_slide_context([query], None) is None
    assert retrieved_slide_context([result, query], None) is None
    context = retrieved_slide_context([query, result], None)
    assert context.sources == ["kb://test/deck.pptx"]
    assert context.query == query["content"]


def test_zoom_renders_the_requested_region_from_pdf_at_its_own_resolution():
    # Left half red, right half blue with a green band across the top 50pt of the right half.
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(400, 200))
    for color, (x, y, width, height) in (
        ((1, 0, 0), (0, 0, 200, 200)),
        ((0, 0, 1), (200, 0, 200, 200)),
        ((0, 1, 0), (200, 150, 200, 50)),
    ):
        pdf.setFillColorRGB(*color)
        pdf.rect(x, y, width, height, stroke=0, fill=1)
    pdf.save()
    data = output.getvalue()
    deck = SlideDeck(
        manifest=DeckManifest(
            original_key="test",
            original_sha256="a" * 64,
            pdf_sha256=hashlib.sha256(data).hexdigest(),
            slides=[SlideEvidence(number=1, native_text="", ocr_text="")],
        ),
        pdf=data,
        checksum="b" * 64,
    )

    def render(crop):
        return Image.open(io.BytesIO(render_pages(deck.pdf, [1], crop=crop)[0])).convert("RGB")

    overview = render(None)
    zoom = render(SlideCrop(left=0.5, top=0.0, right=1.0, bottom=1.0))
    band = render(SlideCrop(left=0.5, top=0.0, right=1.0, bottom=0.25))
    lower = render(SlideCrop(left=0.5, top=0.5, right=1.0, bottom=1.0))

    assert (overview.width, overview.height) == (1600, 800)
    assert (zoom.width, zoom.height) == (1600, 1600)
    assert (band.width, band.height) == (1600, 400)
    assert (lower.width, lower.height) == (1600, 800)
    assert overview.getpixel((400, 400)) == (255, 0, 0)
    assert overview.getpixel((1200, 50)) == (0, 255, 0)
    assert zoom.getpixel((400, 400)) == (0, 0, 255)
    assert zoom.getpixel((400, 100)) == (0, 255, 0)
    # Crop fractions use a top-left origin: the top quarter is the green band, the lower half is blue.
    assert {band.getpixel((x, y)) for x in (0, 800, 1599) for y in (0, 200, 399)} == {(0, 255, 0)}
    assert {lower.getpixel((x, y)) for x in (0, 800, 1599) for y in (0, 400, 799)} == {(0, 0, 255)}


@pytest.mark.parametrize("left", [0.99, 1.0])
def test_zoom_rejects_tiny_or_empty_regions(left):
    with pytest.raises(ValidationError, match="at least 0.02"):
        SlideCrop(left=left, top=0.0, right=1.0, bottom=1.0)
