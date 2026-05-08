# pyright: reportOptionalMemberAccess=false, reportGeneralTypeIssues=false
"""Markdown to DOCX conversion using python-docx + beautifulsoup4 + markdown.

All three are existing or lightweight dependencies — no system binaries needed.

Charts and ``attachment://`` image references are resolved to embedded PNG
images by fetching the underlying attachment bytes from S3 (browser-side
ApexCharts renders the chart, captures it via ``chart.dataURI()``, and uploads
the PNG to the universal attachments endpoint with ``source=chart_png`` —
see ``app/endpoints/attachments.py``). When a chart fence has no
``_rendered_png_file_id`` (e.g. the report was never opened in the browser),
a placeholder paragraph makes the absence visible in the exported document
rather than silently dropping the chart.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
from typing import TYPE_CHECKING, Any, cast

from bs4 import BeautifulSoup, NavigableString, Tag  # pyright: ignore[reportPrivateImportUsage]
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
import markdown

from framework.attachments import fetch_attachment_bytes
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from docx.text.paragraph import Paragraph

logger = get_logger()

_HEADING_MAP = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

# python-docx built-in list styles by nesting level (0-indexed).
_BULLET_STYLES = ["List Bullet", "List Bullet 2", "List Bullet 3"]
_NUMBER_STYLES = ["List Number", "List Number 2", "List Number 3"]


_CHART_BLOCK_RE = re.compile(r"```chart\s*\n([\s\S]*?)```")

# A chart sentinel inserted in place of each chart fence before HTML conversion
# so the walker can hand off to a per-chart embed routine. Markdown ignores
# arbitrary HTML, and BeautifulSoup gives us the tag back as a Tag object.
_CHART_SENTINEL_TAG = "agentflow-chart"

# URI scheme used by the SPA to mark an ``<img src=>`` as a reference to an
# attachment file_id rather than an external URL. The DOCX exporter resolves
# these to embedded pictures; arbitrary external URLs are skipped (we do not
# fetch arbitrary URLs from a server-side rendering pipeline — that's a
# security surface).
_ATTACHMENT_URI_PREFIX = "attachment://"

# Default embed width for chart and attachment images. python-docx preserves
# the image's aspect ratio when only a width is specified.
_DEFAULT_IMAGE_WIDTH = Inches(6.0)

_PLACEHOLDER_TEXT = "[Chart preview not available — open this report in the browser to populate before re-exporting.]"
_SAFE_HYPERLINK_SCHEMES = ("http://", "https://", "mailto:", "tel:")


async def markdown_to_docx(md_text: str, title: str | None = None, *, tenant: str | None = None) -> bytes:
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
            populate ``framework.database.connection._current_tenant`` —
            ``fetch_attachment_bytes`` reads
            ``framework.context.tool_context.current_tenant_id`` (an agent
            execution-time ContextVar) which the request middleware does not
            touch, so its implicit fallback would silently fail.

    Returns:
        DOCX file contents as bytes.
    """
    chart_specs, transformed = _replace_chart_blocks_with_sentinels(md_text)
    html = markdown.markdown(transformed, extensions=["tables", "fenced_code"])
    soup = BeautifulSoup(html, "html.parser")

    # Resolve every referenced attachment up-front so the synchronous walker
    # below does not need to await per node. Fetches run concurrently —
    # duplicates are deduplicated by file_id.
    file_ids = _collect_referenced_file_ids(chart_specs, soup)
    image_bytes_by_id = await _fetch_image_bytes_concurrent(file_ids, tenant=tenant)

    doc = Document()

    if title:
        doc.add_heading(title, level=0)

    _walk(soup, doc, None, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _replace_chart_blocks_with_sentinels(md_text: str) -> tuple[list[dict[str, Any] | None], str]:
    """Replace each chart fence with a sentinel HTML tag carrying its index.

    Returns the parsed specs (in order, with ``None`` for unparseable fences)
    and the transformed markdown that the markdown library will convert.
    """
    specs: list[dict[str, Any] | None] = []

    def _replace(match: re.Match[str]) -> str:
        idx = len(specs)
        raw = match.group(1)
        try:
            spec = json.loads(raw)
            if not isinstance(spec, dict):
                spec = None
        except json.JSONDecodeError:
            spec = None
        specs.append(spec)
        # Inline tag with a leading blank line so markdown treats the sentinel
        # as a block-level element rather than wrapping it inside a paragraph.
        return f'\n\n<{_CHART_SENTINEL_TAG} data-index="{idx}"></{_CHART_SENTINEL_TAG}>\n\n'

    transformed = _CHART_BLOCK_RE.sub(_replace, md_text)
    return specs, transformed


def _collect_referenced_file_ids(
    chart_specs: list[dict[str, Any] | None],
    soup: BeautifulSoup,
) -> set[str]:
    """Collect every attachment file_id referenced by chart specs or img tags."""
    ids: set[str] = set()

    for spec in chart_specs:
        if not spec:
            continue
        file_id = _extract_chart_file_id(spec)
        if file_id:
            ids.add(file_id)

    for img in soup.find_all("img"):
        src = img.get("src") or ""
        file_id = _extract_attachment_file_id(src)
        if file_id:
            ids.add(file_id)

    return ids


def _extract_chart_file_id(spec: dict[str, Any]) -> str | None:
    """Read the ``_rendered_png_file_id`` field off a chart spec."""
    raw = spec.get("_rendered_png_file_id")
    if isinstance(raw, str):
        normalized = raw.strip()
        if normalized:
            return normalized
    return None


def _extract_attachment_file_id(src: str) -> str | None:
    """Parse an ``attachment://<file_id>`` URI; return the file_id or None."""
    if not isinstance(src, str):
        return None
    if not src.startswith(_ATTACHMENT_URI_PREFIX):
        return None
    file_id = src[len(_ATTACHMENT_URI_PREFIX) :].strip()
    return file_id or None


async def _fetch_image_bytes_concurrent(file_ids: set[str], *, tenant: str | None) -> dict[str, bytes]:
    """Fetch every referenced attachment in parallel; missing files map to ``b""``.

    A missing file (FileNotFoundError) is treated as a soft failure so the rest
    of the document still renders. Hard errors (e.g. tenant context missing,
    S3 misconfigured) propagate so the caller surfaces a 500.
    """
    if not file_ids:
        return {}

    ordered_ids = sorted(file_ids)

    async def _safe_fetch(fid: str) -> tuple[str, bytes]:
        try:
            return fid, await fetch_attachment_bytes(fid, tenant=tenant)
        except FileNotFoundError:
            logger.warning(f"Attachment {fid} not found while embedding into DOCX; rendering placeholder")
            return fid, b""

    results = await asyncio.gather(*(_safe_fetch(fid) for fid in ordered_ids))
    return dict(results)


def _walk(
    node: Tag,
    doc: Document,
    paragraph: Paragraph | None,
    *,
    chart_specs: list[dict[str, Any] | None],
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Recursively walk the HTML tree and build DOCX elements."""
    for child in node.children:
        if isinstance(child, NavigableString):
            text = str(child)
            if not text.strip():
                continue
            if paragraph is None:
                paragraph = doc.add_paragraph()
            paragraph.add_run(text)
            continue

        if not isinstance(child, Tag):
            continue

        tag = child.name

        if tag in _HEADING_MAP:
            doc.add_heading(_get_text(child), level=_HEADING_MAP[tag])
            paragraph = None

        elif tag == _CHART_SENTINEL_TAG:
            _embed_chart(child, doc, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)
            paragraph = None

        elif tag == "img":
            _embed_img(child, doc, image_bytes_by_id=image_bytes_by_id)
            paragraph = None

        elif tag == "p":
            paragraph = doc.add_paragraph()
            _walk(child, doc, paragraph, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)
            paragraph = None

        elif tag in ("ul", "ol"):
            _add_list(child, doc, ordered=(tag == "ol"))
            paragraph = None

        elif tag == "table":
            _add_table(child, doc)
            paragraph = None

        elif tag == "pre":
            p = doc.add_paragraph()
            run = p.add_run(_get_text(child))
            run.font.name = "Courier New"
            run.font.size = Pt(9)
            paragraph = None

        elif tag == "blockquote":
            doc.add_paragraph(_get_text(child), style="Quote")
            paragraph = None

        elif tag == "hr":
            doc.add_paragraph("_" * 50)
            paragraph = None

        elif tag in ("strong", "b"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.bold = True

        elif tag in ("em", "i"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.italic = True

        elif tag == "code" and (not child.parent or child.parent.name != "pre"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.font.name = "Courier New"
            run.font.size = Pt(9)

        elif tag == "a":
            if paragraph is None:
                paragraph = doc.add_paragraph()
            _add_hyperlink(paragraph, _get_text(child), child.get("href"))

        elif tag == "br":
            if paragraph is not None:
                paragraph.add_run("\n")

        else:
            _walk(child, doc, paragraph, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)


def _embed_chart(
    sentinel: Tag,
    doc: Document,
    *,
    chart_specs: list[dict[str, Any] | None],
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Embed a chart's rendered PNG, or a visible placeholder when missing."""
    raw_index = sentinel.get("data-index", "")
    try:
        index = int(raw_index)
    except (TypeError, ValueError):
        logger.warning("Chart sentinel missing data-index; rendering placeholder")
        _add_placeholder(doc)
        return

    if index < 0 or index >= len(chart_specs):
        logger.warning(f"Chart sentinel index {index} out of range; rendering placeholder")
        _add_placeholder(doc)
        return

    spec = chart_specs[index]
    if spec is None:
        _add_placeholder(doc)
        return

    file_id = _extract_chart_file_id(spec)
    if not file_id:
        _add_placeholder(doc)
        return

    png_bytes = image_bytes_by_id.get(file_id) or b""
    if not png_bytes:
        _add_placeholder(doc)
        return

    _add_picture(doc, png_bytes)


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
    src = img.get("src") or ""
    file_id = _extract_attachment_file_id(src)
    if not file_id:
        if src:
            logger.warning(
                "Skipping <img> with non-attachment src in DOCX export "
                f"(src={src[:80]!r}); only attachment:// URIs are embedded"
            )
        return

    png_bytes = image_bytes_by_id.get(file_id) or b""
    if not png_bytes:
        logger.warning(f"Attachment {file_id} unavailable for <img> embedding")
        return

    _add_picture(doc, png_bytes)


def _add_picture(doc: Document, image_bytes: bytes) -> None:
    """Add a paragraph containing an embedded picture sized to a sensible default."""
    paragraph = doc.add_paragraph()
    run = paragraph.add_run()
    run.add_picture(io.BytesIO(image_bytes), width=_DEFAULT_IMAGE_WIDTH)


def _add_placeholder(doc: Document) -> None:
    """Add a visible placeholder paragraph for a chart whose PNG is unavailable."""
    paragraph = doc.add_paragraph()
    run = paragraph.add_run(_PLACEHOLDER_TEXT)
    run.italic = True


def _get_text(tag: Tag) -> str:
    """Get all text content from a tag, stripping excess whitespace."""
    return re.sub(r"\s+", " ", tag.get_text()).strip()


def _add_list(list_tag: Tag, doc: Document, ordered: bool, level: int = 0) -> None:
    """Add an ordered or unordered list using built-in DOCX list styles."""
    styles = _NUMBER_STYLES if ordered else _BULLET_STYLES
    style = styles[min(level, len(styles) - 1)]

    for li in list_tag.find_all("li", recursive=False):
        paragraph: Paragraph | None = None
        has_inline_content = False

        def ensure_paragraph() -> Paragraph:
            nonlocal paragraph, has_inline_content
            if paragraph is None:
                paragraph = cast("Paragraph", doc.add_paragraph(style=style))
                has_inline_content = False
            assert paragraph is not None
            return paragraph

        def close_empty_paragraph() -> None:
            nonlocal paragraph, has_inline_content
            if paragraph is not None and not has_inline_content:
                paragraph._element.getparent().remove(paragraph._element)
            paragraph = None
            has_inline_content = False

        for child in li.children:
            if isinstance(child, NavigableString):
                text = str(child)
                if text.strip():
                    ensure_paragraph().add_run(text)
                    has_inline_content = True
            elif isinstance(child, Tag) and child.name in ("ul", "ol"):
                close_empty_paragraph()
                _add_list(child, doc, ordered=(child.name == "ol"), level=level + 1)
            else:
                has_inline_content = _append_inline(child, ensure_paragraph()) or has_inline_content
        close_empty_paragraph()


def _append_inline(node: Tag | NavigableString, paragraph: Paragraph) -> bool:
    """Append inline HTML content to an existing paragraph."""
    if isinstance(node, NavigableString):
        text = str(node)
        if not text.strip():
            return False
        paragraph.add_run(text)
        return True

    if not isinstance(node, Tag):
        return False

    tag = node.name
    text = _get_text(node)

    if tag in ("strong", "b"):
        run = paragraph.add_run(text)
        run.bold = True
        return bool(text)

    if tag in ("em", "i"):
        run = paragraph.add_run(text)
        run.italic = True
        return bool(text)

    if tag == "code":
        run = paragraph.add_run(text)
        run.font.name = "Courier New"
        run.font.size = Pt(9)
        return bool(text)

    if tag == "a":
        _add_hyperlink(paragraph, text, node.get("href"))
        return bool(text)

    if tag == "br":
        paragraph.add_run("\n")
        return True

    appended = False
    for child in node.children:
        appended = _append_inline(child, paragraph) or appended
    return appended


def _add_hyperlink(paragraph: Paragraph, text: str, href: Any) -> None:
    """Add a visibly-styled external hyperlink, or plain text for unsafe hrefs."""
    if not text:
        return
    if not isinstance(href, str):
        paragraph.add_run(text)
        return

    url = href.strip()
    if not url.lower().startswith(_SAFE_HYPERLINK_SCHEMES):
        paragraph.add_run(text)
        return

    rel_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), rel_id)

    run = OxmlElement("w:r")
    run_props = OxmlElement("w:rPr")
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


def _add_table(table_tag: Tag, doc: Document) -> None:
    """Add an HTML table to the document."""
    rows_data: list[list[str]] = []
    for tr in table_tag.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        rows_data.append([_get_text(c) for c in cells])

    if not rows_data:
        return

    max_cols = max(len(r) for r in rows_data)
    if max_cols == 0:
        return

    table = doc.add_table(rows=len(rows_data), cols=max_cols)
    table.style = "Table Grid"

    for i, row_data in enumerate(rows_data):
        for j, cell_text in enumerate(row_data):
            table.rows[i].cells[j].text = cell_text
