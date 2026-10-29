"""Protect real slide content across KB ingestion, attachment previews and full reads."""

from unittest.mock import Mock
import zipfile

import pytest

from framework.attachments.parsers import MAX_TEXT_LENGTH, get_parser
from framework.knowledge.sources import slide_package
from framework.knowledge.sources.file import extract_file_document
from framework.knowledge.sources.slide_errors import SlidePreparationError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def deck_path(tmp_path):
    from PIL import Image
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = "Quarterly spend"
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(0, Inches(1), Inches(5), Inches(1)).text = "Capacity validation required"
    table = slide.shapes.add_table(2, 2, 0, Inches(2), Inches(5), Inches(1)).table
    for row, values in zip(table.rows, [("Supplier", "Share"), ("Atlas", "62%")], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    data = CategoryChartData()
    data.categories = ["Q1", "Q2", "Q3", "Q4"]
    data.add_series("Spend (USD millions)", [2.5, 3, None, 4.5])
    slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, Inches(3), Inches(5), Inches(3), data)
    slide.notes_slide.notes_text_frame.text = "Synthetic example; no verified savings estimate."
    deck.slides.add_slide(deck.slide_layouts[6])
    image_path = tmp_path / "visual.png"
    Image.new("RGB", (2, 2)).save(image_path)
    visual_slide = deck.slides.add_slide(deck.slide_layouts[6])
    visual_slide.shapes.add_picture(str(image_path), 0, 0)
    notes_only = deck.slides.add_slide(deck.slide_layouts[6])
    notes_only.notes_slide.notes_text_frame.text = "Presenter-only instructions remain source content."
    path = tmp_path / "review.PPTX"
    deck.save(path)
    return path


@pytest.mark.asyncio
async def test_powerpoint_upload_and_kb_extract_the_same_slide_evidence(deck_path):
    kb_text, kb_metadata, source_type = await extract_file_document(str(deck_path), full_source=True)
    parser = get_parser(str(deck_path))
    preview = await parser.parse(str(deck_path))
    full = await parser.parse_full(str(deck_path))

    assert preview["text"] == full["text"] == kb_text
    assert preview["structured"] == full["structured"] == kb_metadata
    assert source_type == "powerpoint"
    assert preview["summary"] == "PowerPoint with 4 slides"
    assert [s["slide_number"] for s in kb_metadata["slides"]] == [1, 2, 3, 4]
    for evidence in (
        "Quarterly spend",
        "Capacity validation required",
        "Atlas | 62%",
        "Series: Spend (USD millions)",
        "Q1: 2.5",
        "Q3: [missing]",
        "Q4: 4.5",
        "[Speaker Notes: Synthetic example; no verified savings estimate.]",
        "=== SLIDE 2:",
        "=== SLIDE 3:",
        "=== SLIDE 4:",
        "[Speaker Notes: Presenter-only instructions remain source content.]",
        "[Image: visual contents have not been extracted]",
    ):
        assert evidence in kb_text
    assert kb_text.index("Quarterly spend") < kb_text.index("Capacity validation") < kb_text.index("Atlas | 62%")


@pytest.mark.asyncio
async def test_large_powerpoint_preview_retains_full_text_for_later_read_file(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = "x" * (MAX_TEXT_LENGTH + 1)
    slide.notes_slide.notes_text_frame.text = "Late-slide evidence must remain retrievable."
    path = tmp_path / "large.pptx"
    deck.save(path)
    parser = get_parser(str(path))

    preview = await parser.parse(str(path))
    full = await parser.parse_full(str(path))

    assert preview["content_preview_truncated"] is True
    assert preview["text"].endswith("[... content truncated ...]")
    assert "Late-slide evidence must remain retrievable." not in preview["text"]
    assert full["text"].endswith("[Speaker Notes: Late-slide evidence must remain retrievable.]")
    assert "content_preview_truncated" not in full


@pytest.mark.asyncio
async def test_corrupt_powerpoint_is_not_reported_as_readable_text(tmp_path):
    path = tmp_path / "broken.pptx"
    path.write_bytes(b"Not a PowerPoint package")
    with pytest.raises(zipfile.BadZipFile):
        await get_parser(str(path)).parse(str(path))


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["expanded_size", "duplicate_member"])
async def test_native_powerpoint_rejects_unsafe_archive_before_decompression(deck_path, monkeypatch, defect):
    import pptx

    if defect == "expanded_size":
        monkeypatch.setattr(slide_package, "MAX_PACKAGE_BYTES", 256 * 1024)
        with zipfile.ZipFile(deck_path, "a", compression=zipfile.ZIP_DEFLATED) as package:
            package.writestr("unused-padding.bin", b"x" * (256 * 1024 + 1))
        message = "expanded package exceeds"
    else:
        with zipfile.ZipFile(deck_path, "a") as package, pytest.warns(UserWarning, match="Duplicate name"):
            package.writestr("ppt/presentation.xml", b"duplicate")
        message = "duplicate package entries"
    presentation = Mock(side_effect=AssertionError("Unsafe archive reached the decompressor"))
    monkeypatch.setattr(pptx, "Presentation", presentation)
    with pytest.raises(SlidePreparationError, match=message):
        await get_parser(str(deck_path)).parse(str(deck_path))
    presentation.assert_not_called()
