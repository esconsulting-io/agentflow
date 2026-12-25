from __future__ import annotations

import io
import json

from bs4 import BeautifulSoup
from docx import Document
from docx.oxml.ns import qn
from PIL import Image

from agentflow_core.artifacts.report_charts import validate_report_charts
from agentflow_core.artifacts.report_markdown import render_markdown_to_html
from agentflow_core.attachments.docx_export import render_report_docx
from agentflow_core.attachments.pdf_export import prepare_report_pdf, render_report_pdf
from agentflow_core.utils import pdf_pages


def _chart_png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (37, 99, 235)).save(buffer, format="PNG")
    return buffer.getvalue()


async def test_consecutive_report_charts_export_as_separate_blocks_within_the_page_width():
    images = {"chart-a": _chart_png(1456, 770), "chart-b": _chart_png(1456, 650)}
    fences = "".join(
        "```chart\n"
        + json.dumps(
            {
                "type": "bar",
                "rows": [{"region": "North", "revenue": 1}],
                "label_key": "region",
                "series": [{"key": "revenue", "label": "Revenue"}],
                "_rendered_png_file_id": file_id,
            }
        )
        + "\n```\n"
        for file_id in images
    )
    markdown = "Two charts in a row.\n\n" + fences + "\nAfter.\n"
    validate_report_charts(markdown, saved_markdown=None)

    specs, soup = prepare_report_pdf(markdown)
    with pdf_pages.open_pdf(render_report_pdf(specs, soup, title="Layout", image_bytes_by_id=images)) as pdf:
        page = pdf[0]
        content_left, content_right = 54, page.get_width() - 54
        first, second = pdf_pages.image_boxes(page)
    for (x0, y0, x1, y1), (pixel_width, pixel_height) in ((first, (1456, 770)), (second, (1456, 650))):
        assert content_left - 1 <= x0 and x1 <= content_right + 1
        assert x1 - x0 > 0.95 * (content_right - content_left)
        assert abs((y1 - y0) / (x1 - x0) - pixel_height / pixel_width) < 0.01
    assert second[1] >= first[3], "each chart is its own block, stacked rather than side by side"

    specs, html_text = render_markdown_to_html(markdown)
    document = Document(
        io.BytesIO(
            render_report_docx(specs, BeautifulSoup(html_text, "html.parser"), title="Layout", image_bytes_by_id=images)
        )
    )
    section = document.sections[-1]
    assert section.page_width is not None and section.left_margin is not None and section.right_margin is not None
    usable = section.page_width - section.left_margin - section.right_margin
    pictures = [p for p in document.paragraphs if p._element.findall(".//" + qn("w:drawing"))]
    assert len(pictures) == 2
    for paragraph in pictures:
        assert len(paragraph._element.findall(".//" + qn("w:drawing"))) == 1
    assert [shape.width for shape in document.inline_shapes] == [usable, usable]
