# pyright: reportOptionalMemberAccess=false, reportGeneralTypeIssues=false
"""Markdown to DOCX conversion using python-docx + BeautifulSoup + Markdown-it.

All three are existing or lightweight dependencies — no system binaries needed.

Charts and ``attachment://`` image references are resolved to embedded PNG
images by fetching the underlying attachment bytes from S3 (browser-side
ApexCharts renders the chart, captures it via ``chart.dataURI()``, and uploads
the PNG to the universal attachments endpoint with ``source=chart_png`` —
see ``app/endpoints/attachments.py``). When a chart fence has no
``_rendered_png_file_id`` (e.g. the report was never opened in the browser),
a placeholder paragraph makes the absence visible in the exported document
rather than silently dropping the chart.

Chart-fence parsing, ``attachment://`` URI handling, and the concurrent fetcher
are shared with the PDF exporter via ``framework.attachments.markdown_render``.
"""

from __future__ import annotations

import io
import re
from typing import TYPE_CHECKING, Any, cast

from bs4 import BeautifulSoup, NavigableString, Tag  # pyright: ignore[reportPrivateImportUsage]
from docx import Document
from docx.image.exceptions import InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Inches, Length, Pt

from agentflow_core.artifacts.report_markdown import CHART_SENTINEL_TAG, render_markdown_to_html
from agentflow_core.attachments.markdown_render import (
    CHART_PLACEHOLDER_TEXT,
    IMAGE_PLACEHOLDER_TEXT,
    collect_referenced_file_ids,
    extract_attachment_file_id,
    extract_chart_file_id,
    fetch_image_bytes_concurrent,
    get_string_attr,
)
from agentflow_core.attachments.report_embeds import embed_saved_artifacts
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from docx.text.paragraph import Paragraph

logger = get_logger()

_HEADING_MAP = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

# python-docx built-in list styles by nesting level (0-indexed).
_BULLET_STYLES = ["List Bullet", "List Bullet 2", "List Bullet 3"]
_NUMBER_STYLES = ["List Number", "List Number 2", "List Number 3"]


# Default embed width for chart and attachment images. python-docx preserves
# the image's aspect ratio when only a width is specified.
_DEFAULT_IMAGE_WIDTH = Inches(6.0)

_SAFE_HYPERLINK_SCHEMES = ("http://", "https://", "mailto:", "tel:")
_PICTURE_ERRORS = (InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError)


class _DocxBookmarks:
    """Map HTML destinations to Word-safe bookmark names within one export."""

    def __init__(self, soup: BeautifulSoup) -> None:
        self._targets: dict[str, tuple[int, str]] = {}
        self._written: set[str] = set()
        for node in soup.select("[id]"):
            identity = get_string_attr(node, "id")
            if identity and identity not in self._targets:
                index = len(self._targets) + 1
                self._targets[identity] = (index, f"report_anchor_{index}")

    def add(self, node: Tag, paragraph: Paragraph) -> None:
        for destination in (node, *node.parents):
            identity = get_string_attr(destination, "id")
            if identity not in self._targets or identity in self._written:
                continue
            index, name = self._targets[identity]
            start = OxmlElement("w:bookmarkStart")
            start.set(qn("w:id"), str(index))
            start.set(qn("w:name"), name)
            end = OxmlElement("w:bookmarkEnd")
            end.set(qn("w:id"), str(index))
            paragraph._p.extend([start, end])
            self._written.add(identity)

    def target(self, href: str) -> str | None:
        destination = self._targets.get(href[1:]) if href.startswith("#") else None
        return destination[1] if destination else None


async def markdown_to_docx(
    md_text: str,
    title: str | None = None,
    *,
    tenant: str | None = None,
    conversation_id: str | None = None,
) -> bytes:
    """Convert a Markdown string to DOCX bytes.

    Args:
        md_text: Markdown content. `````chart`` fences are replaced
            with embedded PNG images when their JSON spec carries a
            ``_rendered_png_file_id`` field; otherwise a visible placeholder
            paragraph is inserted. ``<img src="attachment://<file_id>">``
            references are resolved the same way.
        title: Optional document title (added as Heading 0).
        tenant: Tenant name used to scope attachment fetches. Required when
            the markdown references chart PNGs or ``attachment://`` images.
            Web-request callers must pass this explicitly because they only
            populate ``framework.database.CURRENT_TENANT`` —
            ``fetch_attachment_bytes`` reads
            ``framework.context.tool_context.current_tenant_id`` (an agent
            execution-time ContextVar) which the request middleware does not
            touch, so its implicit fallback would silently fail.
        conversation_id: Optional conversation boundary for embedded
            ``attachment://`` and chart PNG file_ids. When provided, referenced
            attachments from another conversation render as placeholders.

    Returns:
        DOCX file contents as bytes.
    """
    chart_specs, html = render_markdown_to_html(md_text)
    soup = BeautifulSoup(html, "html.parser")

    # Resolve every referenced attachment up-front so the synchronous walker
    # below does not need to await per node. Fetches run concurrently —
    # duplicates are deduplicated by file_id.
    local_images = await embed_saved_artifacts(soup, conversation_id)
    file_ids = collect_referenced_file_ids(chart_specs, soup) - local_images.keys()
    image_bytes_by_id = await fetch_image_bytes_concurrent(file_ids, tenant=tenant, conversation_id=conversation_id)
    image_bytes_by_id.update(local_images)
    return render_report_docx(chart_specs, soup, title=title, image_bytes_by_id=image_bytes_by_id)


def render_report_docx(
    chart_specs: list[JsonObject | None],
    soup: BeautifulSoup,
    *,
    title: str | None,
    image_bytes_by_id: dict[str, bytes],
) -> bytes:
    """Build a parsed report as DOCX with its already-fetched chart and attachment images."""
    bookmarks = _DocxBookmarks(soup)
    doc = Document()

    if title:
        doc.add_heading(title, level=0)

    _walk(soup, doc, None, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id, bookmarks=bookmarks)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _walk(
    node: Tag,
    doc: Document,
    paragraph: Paragraph | None,
    *,
    bookmarks: _DocxBookmarks,
    paragraph_style: str | None = None,
    chart_specs: list[dict[str, Any] | None],
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Recursively walk the HTML tree and build DOCX elements."""
    for child in node.children:
        if isinstance(child, NavigableString):
            if paragraph is None:
                if not str(child).strip():
                    continue
                paragraph = cast("Paragraph", doc.add_paragraph(style=paragraph_style))
            _append_inline(child, paragraph, bookmarks=bookmarks)
            continue

        if not isinstance(child, Tag):
            continue

        tag = child.name

        if tag in _HEADING_MAP:
            heading = doc.add_heading(level=_HEADING_MAP[tag])
            _append_inline(child, heading, bookmarks=bookmarks)
            paragraph = None

        elif tag == CHART_SENTINEL_TAG:
            _embed_chart(child, doc, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)
            paragraph = None

        elif tag == "img":
            _embed_img(child, doc, image_bytes_by_id=image_bytes_by_id)
            paragraph = None

        elif tag == "p":
            paragraph = cast("Paragraph", doc.add_paragraph(style=paragraph_style))
            if "report-quiz-prompt" in child.get_attribute_list("class"):
                paragraph.paragraph_format.keep_with_next = True
            if "after-report-table" in child.get_attribute_list("class"):
                paragraph.paragraph_format.space_before = Pt(12)
            bookmarks.add(child, paragraph)
            _walk(
                child, doc, paragraph, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id, bookmarks=bookmarks
            )
            paragraph = None

        elif tag in ("ul", "ol"):
            _add_list(child, doc, ordered=(tag == "ol"), bookmarks=bookmarks)
            paragraph = None

        elif tag == "table":
            _add_table(child, doc, bookmarks=bookmarks)
            paragraph = None

        elif tag == "pre":
            p = doc.add_paragraph()
            bookmarks.add(child, p)
            run = p.add_run(child.get_text())
            run.font.name = "Courier New"
            run.font.size = Pt(9)
            paragraph = None

        elif tag == "blockquote":
            _walk(
                child,
                doc,
                None,
                chart_specs=chart_specs,
                image_bytes_by_id=image_bytes_by_id,
                bookmarks=bookmarks,
                paragraph_style="Quote",
            )
            paragraph = None

        elif tag == "hr":
            bookmarks.add(child, doc.add_paragraph("_" * 50))
            paragraph = None

        elif tag in ("strong", "b", "em", "i", "code", "a", "br", "sup"):
            if paragraph is None:
                paragraph = cast("Paragraph", doc.add_paragraph(style=paragraph_style))
            _append_inline(child, paragraph, bookmarks=bookmarks)

        else:
            _walk(
                child, doc, paragraph, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id, bookmarks=bookmarks
            )


def _embed_chart(
    sentinel: Tag,
    doc: Document,
    *,
    chart_specs: list[dict[str, Any] | None],
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Embed a chart's rendered PNG, or a visible placeholder when missing."""
    raw_index = get_string_attr(sentinel, "data-index")
    try:
        index = int(raw_index)
    except (TypeError, ValueError):
        logger.warning(
            "Chart sentinel missing data-index; rendering placeholder", event="docx_export.chart.index_missing"
        )
        _add_placeholder(doc)
        return

    if index < 0 or index >= len(chart_specs):
        logger.warning(
            f"Chart sentinel index {index} out of range; rendering placeholder",
            event="docx_export.chart.index_out_of_range",
        )
        _add_placeholder(doc)
        return

    spec = chart_specs[index]
    if spec is None:
        _add_placeholder(doc)
        return

    file_id = extract_chart_file_id(spec)
    if not file_id:
        _add_placeholder(doc)
        return

    png_bytes = image_bytes_by_id.get(file_id) or b""
    if not png_bytes:
        _add_placeholder(doc)
        return

    section = doc.sections[-1]
    if section.page_width is None or section.left_margin is None or section.right_margin is None:
        raise RuntimeError("The DOCX template must define page width and margins")
    # Each chart is its own paragraph at the page's usable width; python-docx keeps the aspect ratio.
    usable_width = Emu(section.page_width - section.left_margin - section.right_margin)
    if not _add_picture_if_supported(doc, png_bytes, width=usable_width):
        _add_placeholder(doc)


def _embed_img(
    img: Tag,
    doc: Document,
    *,
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Embed an ``<img>`` tag whose src is an ``attachment://<file_id>``.

    Arbitrary external URLs are skipped with a warning — server-side fetching of
    arbitrary URLs is a security surface we do not open here.
    """
    src = get_string_attr(img, "src")
    file_id = extract_attachment_file_id(src)
    if not file_id:
        if src:
            logger.warning(
                "Skipping <img> with non-attachment src in DOCX export "
                f"(src={src[:80]!r}); only attachment:// URIs are embedded",
                event="docx_export.image.non_attachment_skipped",
            )
        return

    png_bytes = image_bytes_by_id.get(file_id) or b""
    if not png_bytes:
        logger.warning(
            f"Attachment {file_id} unavailable for <img> embedding", event="docx_export.image.attachment_unavailable"
        )
        _add_image_placeholder(doc)
        return

    if not _add_picture_if_supported(doc, png_bytes):
        _add_image_placeholder(doc)


def _add_picture_if_supported(doc: Document, image_bytes: bytes, *, width: Length = _DEFAULT_IMAGE_WIDTH) -> bool:
    """Return whether python-docx accepted the embedded picture."""
    paragraph = doc.add_paragraph()
    run = paragraph.add_run()
    try:
        run.add_picture(io.BytesIO(image_bytes), width=width)
    except _PICTURE_ERRORS as exc:
        parent = paragraph._element.getparent()
        if parent is not None:
            parent.remove(paragraph._element)
        logger.warning(
            "DOCX image embedding failed; rendering placeholder",
            event="docx_export.image_embed_failed",
            data={"error": str(exc)[:160]},
        )
        return False
    return True


def _add_placeholder(doc: Document) -> None:
    """Add a visible placeholder paragraph for a chart whose PNG is unavailable."""
    paragraph = doc.add_paragraph()
    run = paragraph.add_run(CHART_PLACEHOLDER_TEXT)
    run.italic = True


def _add_image_placeholder(doc: Document) -> None:
    """Add a visible placeholder paragraph for an image whose bytes are unavailable."""
    paragraph = doc.add_paragraph()
    run = paragraph.add_run(IMAGE_PLACEHOLDER_TEXT)
    run.italic = True


def _get_text(tag: Tag) -> str:
    """Get all text content from a tag, stripping excess whitespace."""
    return re.sub(r"\s+", " ", tag.get_text()).strip()


def _add_list(list_tag: Tag, doc: Document, ordered: bool, level: int = 0, *, bookmarks: _DocxBookmarks) -> None:
    """Give each ordered list its own counter while reusing the built-in style."""
    styles = _NUMBER_STYLES if ordered else _BULLET_STYLES
    style_level = min(level, len(styles) - 1)
    style = styles[style_level]
    continuation_style = f"List Continue {style_level + 1}" if style_level else "List Continue"
    numbering_id = None
    if ordered:
        numbering = doc.part.numbering_part.element
        template_num_id = doc.styles[style].element.pPr.numPr.numId.val
        template = numbering.num_having_numId(template_num_id)
        instance = numbering.add_num(template.abstractNumId.val)
        instance.add_lvlOverride(0).add_startOverride(int(get_string_attr(list_tag, "start", "1")))
        numbering_id = instance.numId

    paragraph: Paragraph | None = None
    has_inline_content = False
    item_has_marker = False

    def ensure_paragraph(item: Tag) -> Paragraph:
        nonlocal paragraph, has_inline_content
        if paragraph is None:
            paragraph = cast("Paragraph", doc.add_paragraph(style=continuation_style if item_has_marker else style))
            if numbering_id is not None and not item_has_marker:
                num_pr = paragraph._p.get_or_add_pPr().get_or_add_numPr()
                num_pr.get_or_add_ilvl().val = 0
                num_pr.get_or_add_numId().val = numbering_id
            bookmarks.add(item, paragraph)
            has_inline_content = False
        assert paragraph is not None
        return paragraph

    def finish_paragraph() -> None:
        nonlocal paragraph, has_inline_content, item_has_marker
        if paragraph is not None and not has_inline_content:
            paragraph._element.getparent().remove(paragraph._element)
        elif paragraph is not None:
            item_has_marker = True
        paragraph = None
        has_inline_content = False

    for li in list_tag.find_all("li", recursive=False):
        item_has_marker = False
        for child in li.children:
            if isinstance(child, NavigableString):
                # Block-tag layout newlines are not part of the visible list text.
                text = str(child).strip("\n")
                if text.strip() or (paragraph is not None and has_inline_content and text):
                    ensure_paragraph(li).add_run(text)
                    has_inline_content = True
            elif isinstance(child, Tag) and child.name in ("ul", "ol"):
                finish_paragraph()
                _add_list(child, doc, ordered=(child.name == "ol"), level=level + 1, bookmarks=bookmarks)
            elif isinstance(child, Tag) and child.name == "p":
                finish_paragraph()
                current = ensure_paragraph(li)
                has_inline_content = _append_inline(child, current, bookmarks=bookmarks)
                finish_paragraph()
            elif isinstance(child, Tag):
                has_inline_content = (
                    _append_inline(child, ensure_paragraph(li), bookmarks=bookmarks) or has_inline_content
                )
        finish_paragraph()


def _append_inline(
    node: Tag | NavigableString,
    paragraph: Paragraph,
    *,
    bookmarks: _DocxBookmarks,
    bold: bool = False,
    italic: bool = False,
    superscript: bool = False,
) -> bool:
    """Preserve inline formatting and note navigation across paragraphs, lists and cells."""
    if isinstance(node, NavigableString):
        text = re.sub(r"[ \t\r\n]+", " ", str(node))
        if not text:
            return False
        run = paragraph.add_run(text)
        run.bold = True if bold else None
        run.italic = True if italic else None
        run.font.superscript = True if superscript else None
        return True

    bookmarks.add(node, paragraph)
    tag = node.name
    bold = bold or tag in {"strong", "b"}
    italic = italic or tag in {"em", "i"}
    superscript = superscript or tag == "sup"

    if tag == "code":
        text = node.get_text()
        run = paragraph.add_run(text)
        run.font.name = "Courier New"
        run.font.size = Pt(9)
        run.bold = True if bold else None
        run.italic = True if italic else None
        return bool(text)
    if tag == "a":
        text = _get_text(node)
        _add_hyperlink(
            paragraph, text, node.get("href"), bookmarks=bookmarks, superscript=superscript, bold=bold, italic=italic
        )
        return bool(text)
    if tag == "br":
        paragraph.add_run("\n")
        return True

    appended = False
    for child in node.children:
        if isinstance(child, Tag | NavigableString):
            appended = (
                _append_inline(child, paragraph, bookmarks=bookmarks, bold=bold, italic=italic, superscript=superscript)
                or appended
            )
    return appended


def _add_hyperlink(
    paragraph: Paragraph,
    text: str,
    href: Any,
    *,
    bookmarks: _DocxBookmarks,
    superscript: bool = False,
    bold: bool = False,
    italic: bool = False,
) -> None:
    """Keep external links and known in-document destinations navigable."""
    if not text:
        return
    if not isinstance(href, str):
        paragraph.add_run(text)
        return

    url = href.strip()
    target = bookmarks.target(url)
    if target is None and not url.lower().startswith(_SAFE_HYPERLINK_SCHEMES):
        paragraph.add_run(text)
        return

    hyperlink = OxmlElement("w:hyperlink")
    if target is not None:
        hyperlink.set(qn("w:anchor"), target)
    else:
        rel_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
        hyperlink.set(qn("r:id"), rel_id)

    run = OxmlElement("w:r")
    run_props = OxmlElement("w:rPr")
    if bold:
        run_props.append(OxmlElement("w:b"))
    if italic:
        run_props.append(OxmlElement("w:i"))
    if superscript:
        align = OxmlElement("w:vertAlign")
        align.set(qn("w:val"), "superscript")
        run_props.append(align)
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    run_props.append(color)
    run_props.append(underline)
    run.append(run_props)

    text_node = OxmlElement("w:t")
    if text[:1].isspace() or text[-1:].isspace():
        text_node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    text_node.text = text
    run.append(text_node)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _add_table(table_tag: Tag, doc: Document, *, bookmarks: _DocxBookmarks) -> None:
    """Add an HTML table to the document."""
    rows_data: list[list[Tag]] = []
    for tr in table_tag.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        rows_data.append(cells)

    if not rows_data:
        return

    max_cols = max(len(r) for r in rows_data)
    if max_cols == 0:
        return

    table = doc.add_table(rows=len(rows_data), cols=max_cols)
    embedded = "report-embed-table" in table_tag.get_attribute_list("class")
    table.style = "Light Shading" if embedded else "Table Grid"

    if rows_data[0] and rows_data[0][0].name == "th":
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for i, row_data in enumerate(rows_data):
        for j, cell_tag in enumerate(row_data):
            paragraph = table.rows[i].cells[j].paragraphs[0]
            if embedded:
                paragraph.paragraph_format.space_before = paragraph.paragraph_format.space_after = Pt(4)
            _append_inline(cell_tag, paragraph, bookmarks=bookmarks)
