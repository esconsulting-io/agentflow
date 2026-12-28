"""Markdown to PDF conversion using xhtml2pdf (pure Python, no system deps).

Pipeline:

1. Replace ``chart`` fences with sentinel HTML elements so the markdown library
   leaves them alone (shared with the DOCX exporter via
   ``framework.attachments.markdown_render``).
2. Render the markdown to HTML with the same extensions as the DOCX path.
3. Resolve every referenced attachment (chart PNGs + ``attachment://`` images)
   into bytes via the shared concurrent fetcher.
4. Rewrite chart sentinels into ``<img>`` elements pointing at base64 ``data:``
   URIs and rewrite ``attachment://`` URIs the same way; missing attachments
   fall back to a visible placeholder paragraph so the absence is obvious in
   the rendered PDF.
5. Hand the document HTML to ``xhtml2pdf.pisa`` and capture the PDF bytes.

Design choice — ``xhtml2pdf>=0.2.17`` is pinned to pull in the
CVE-2024-25885 fix while installing ``reportlab`` without the optional
``[pycairo]`` extra so no system Cairo binaries are required.
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import re
from typing import Any, cast

from bs4 import BeautifulSoup, Comment, Tag  # pyright: ignore[reportPrivateImportUsage]
from PIL import Image
from xhtml2pdf import pisa
from xhtml2pdf.context import pisaContext

from agentflow_core.artifacts.report_markdown import CHART_SENTINEL_TAG, render_markdown_to_html
from agentflow_core.attachments.markdown_render import (
    CHART_PLACEHOLDER_TEXT,
    collect_referenced_file_ids,
    extract_attachment_file_id,
    extract_chart_file_id,
    fetch_image_bytes_concurrent,
    get_string_attr,
)
from agentflow_core.attachments.report_embeds import embed_saved_artifacts
from agentflow_core.core_paths import PACKAGE_ROOT
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()

_DEFAULT_TITLE = "Report"
_CJK_FONT = PACKAGE_ROOT / "services" / "fonts" / "droid_sans_fallback" / "DroidSansFallback.ttf"
_CJK_TEXT = re.compile(r"[\u1100-\u11ff\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+")

# The content box of the @page rule below (letter, 0.75in margins), in points. xhtml2pdf ignores max-width,
# so each chart image gets explicit dimensions that fit this box.
_CONTENT_WIDTH_PT = 612 - 2 * 54
_CONTENT_HEIGHT_PT = 792 - 2 * 54
_PT_PER_CSS_PX = 0.75

# Conservative print stylesheet keeps the PDF readable with default fonts and
# wraps long table cells. xhtml2pdf supports a subset of CSS; everything used
# here is documented as supported.
# Its CJK wrapping mode breaks long code lines by character; it does not add font coverage.
_PDF_BASE_CSS = """
@page { size: letter; margin: 0.75in; }
body { font-family: Helvetica, Arial, sans-serif; font-size: 11pt; line-height: 1.4; color: #1a1a1a; }
h1 { font-size: 22pt; margin: 0 0 14pt 0; }
h2 { font-size: 17pt; margin: 18pt 0 8pt 0; }
h3 { font-size: 14pt; margin: 14pt 0 6pt 0; }
h4, h5, h6 { font-size: 12pt; margin: 12pt 0 4pt 0; }
h1, h2, h3, h4, h5, h6 { -pdf-keep-with-next: true; }
p { margin: 0 0 8pt 0; }
ul, ol { margin: 0 0 8pt 18pt; }
li { margin-bottom: 2pt; }
.report-list { margin: 0 0 0 18pt; }
.report-list-item { margin-bottom: 2pt; }
.report-quiz-prompt, .report-list-lead { -pdf-keep-with-next: true; }
.footnote-item { margin: 0 0 8pt 18pt; }
table { width: 100%; border-collapse: collapse; margin: 8pt 0; }
th, td { -pdf-word-wrap: CJK; border: 1px solid #888; padding: 4pt 6pt; vertical-align: top; }
th { background-color: #efefef; font-weight: bold; }
.report-embed-table th, .report-embed-table td { border: 0.5pt solid #cbd2db; text-align: left; padding: 5pt 8pt; }
.report-embed-table th { background-color: #f1f4f7; }
.after-report-table { margin-top: 12pt; }
.report-code {
  margin: 6pt 0;
}
pre {
  background-color: #f4f4f4; margin: 0; padding: 0 6pt; border: 0;
  font-family: Courier, monospace; font-size: 9pt; white-space: pre;
  -pdf-word-wrap: CJK;
}
code { font-family: Courier, monospace; font-size: 9pt; }
blockquote { border-left: 3px solid #888; margin: 6pt 0; padding-left: 10pt; color: #555; }
img { max-width: 100%; }
.report-chart { margin: 6pt 0 10pt 0; }
.chart-placeholder { font-style: italic; color: #555; margin: 6pt 0; }
"""


async def markdown_to_pdf(
    md_text: str,
    title: str | None = None,
    *,
    tenant: str | None = None,
    conversation_id: str | None = None,
) -> bytes:
    """Convert a Markdown string to PDF bytes.

    Args:
        md_text: Markdown content. ``chart`` fences and ``attachment://``
            image references resolve to embedded PNGs the same way the DOCX
            exporter handles them.
        title: Optional document title. Becomes the first ``<h1>`` in the
            rendered HTML and the PDF's title metadata.
        tenant: Tenant name used to scope attachment fetches. Required when
            the markdown references chart PNGs or ``attachment://`` images.
        conversation_id: Optional conversation boundary for embedded
            ``attachment://`` and chart PNG file_ids. When provided, referenced
            attachments from another conversation render as placeholders.

    Returns:
        PDF file contents as bytes.

    Raises:
        ToolError: When xhtml2pdf reports a render failure (malformed HTML,
            unsupported CSS, missing image bytes, etc.). The agent surfaces
            the error so the user sees it instead of an empty download.
    """
    chart_specs, soup = prepare_report_pdf(md_text)
    local_images = await embed_saved_artifacts(soup, conversation_id)
    file_ids = collect_referenced_file_ids(chart_specs, soup) - local_images.keys()
    image_bytes_by_id = await fetch_image_bytes_concurrent(file_ids, tenant=tenant, conversation_id=conversation_id)
    image_bytes_by_id.update(local_images)
    return render_report_pdf(chart_specs, soup, title=title, image_bytes_by_id=image_bytes_by_id)


def prepare_report_pdf(md_text: str) -> tuple[list[JsonObject | None], BeautifulSoup]:
    """Parse report Markdown into the chart specs and the print-safe HTML tree the PDF is drawn from."""
    chart_specs, body_html = render_markdown_to_html(md_text)
    soup = BeautifulSoup(body_html, "html.parser")
    _strip_dangerous_tags(soup)
    _strip_external_css(soup)
    _rewrite_code_blocks(soup)
    _prepare_footnote_navigation(soup)
    _prepare_list_markers(soup)
    return chart_specs, soup


def render_report_pdf(
    chart_specs: list[JsonObject | None],
    soup: BeautifulSoup,
    *,
    title: str | None,
    image_bytes_by_id: dict[str, bytes],
) -> bytes:
    """Draw a prepared report as PDF with its already-fetched chart and attachment images."""
    _rewrite_chart_sentinels(soup, chart_specs=chart_specs, image_bytes_by_id=image_bytes_by_id)
    _rewrite_attachment_images(soup, image_bytes_by_id=image_bytes_by_id)

    document_title = (title or "").strip() or _DEFAULT_TITLE
    if title and title.strip():
        heading = soup.new_tag("h1")
        heading.string = document_title
        soup.insert(0, heading)
    cjk_css = _prepare_cjk_text(soup)
    full_html = (
        "<!DOCTYPE html><html><head>"
        f'<meta charset="utf-8">'
        f"<title>{html_lib.escape(document_title)}</title>"
        f"<style>{_PDF_BASE_CSS}{cjk_css}</style>"
        "</head><body>"
        f"{soup.decode()}"
        "</body></html>"
    )

    buf = io.BytesIO()
    result = cast(pisaContext, pisa.CreatePDF(src=full_html, dest=buf, link_callback=_block_external_pdf_resources))
    if result.err:
        raise ToolError(
            f"Failed to render report PDF (xhtml2pdf reported {result.err} error(s)).",
            tool_name="markdown_to_pdf",
        )
    return buf.getvalue()


def _prepare_cjk_text(soup: BeautifulSoup) -> str:
    """Embed the bundled Droid Sans Fallback font only for CJK runs; retain Latin styles and code spacing."""
    found = False
    for text in list(soup.find_all(string=_CJK_TEXT)):
        if isinstance(text, Comment) or text.parent is None or text.parent.name == "style":
            continue
        pieces: list[Tag | str] = []
        start = 0
        for match in _CJK_TEXT.finditer(str(text)):
            pieces.append(str(text)[start : match.start()])
            span = soup.new_tag("span", attrs={"class": "report-cjk"})
            span.string = match.group()
            pieces.append(span)
            start = match.end()
        pieces.append(str(text)[start:])
        text.replace_with(*pieces)
        found = True
    if not found:
        return ""
    # A subset of the TrueType font is embedded by ReportLab, so downloads work offline in any viewer.
    encoded = base64.b64encode(_CJK_FONT.read_bytes()).decode("ascii")
    return (
        f"@font-face {{ font-family: ReportCJK; src: url(data:font/ttf;base64,{encoded}); }}"
        ".report-cjk { font-family: ReportCJK; }"
    )


def _prepare_list_markers(soup: BeautifulSoup) -> None:
    """Keep Markdown markers through paragraph/inline resets and zero-based starts."""
    for listing in soup.select('ol[data-report-list="markdown"], ul[data-report-list="markdown"]'):
        ordered = listing.name == "ol"
        number = int(get_string_attr(listing, "start", "1")) if ordered else 1
        for item in listing.find_all("li", recursive=False):
            first = next((child for child in item.contents if not isinstance(child, str) or child.strip()), None)
            destination = first if isinstance(first, Tag) and first.name == "p" else item
            destination.insert(0, f"{number}. " if ordered else "• ")
            if destination is not item and destination.find_next_sibling() is not None:
                destination["class"] = "report-list-lead"
            item.name = "div"
            item["class"] = "report-list-item"
            number += 1
        listing.name = "div"
        listing["class"] = "report-list"
        # Native xhtml2pdf list endings add a Spacer; div endings do not.
        listing.insert_after(soup.new_tag("pdf:spacer", attrs={"height": "8pt"}))


def _prepare_footnote_navigation(soup: BeautifulSoup) -> None:
    """xhtml2pdf resolves named anchors, not the plugin's HTML id attributes."""
    for reference in soup.select(".footnote-ref > a[id]"):
        reference["name"] = get_string_attr(reference, "id")
    for number, note in enumerate(soup.select("li.footnote-item[id]"), start=1):
        paragraph = note.find("p", recursive=False)
        destination = paragraph if paragraph is not None else note
        destination.insert(0, f"{number}. ")
        destination.insert(0, soup.new_tag("a", attrs={"name": get_string_attr(note, "id")}))
        # xhtml2pdf loses list markers on multi-paragraph items. Print the
        # note number explicitly while retaining each paragraph and destination.
        note.name = "div"
    for notes in soup.select("ol.footnotes-list"):
        notes.name = "div"
    for backlink in soup.select("a.footnote-backref"):
        backlink.string = "Back"


def _block_external_pdf_resources(uri: str, _rel: str) -> str | None:
    """``link_callback`` for ``pisa.CreatePDF`` — inner fence on resource fetches.

    The outer fence is ``_strip_dangerous_tags`` / ``_strip_external_css``,
    which run before the HTML reaches xhtml2pdf and remove the only tags
    capable of triggering a fetch (``<link>``, ``<style>`` with ``url(``,
    inline ``style="...url(...)"``, ``<img>`` with non-``attachment://`` src).
    Returning ``None`` here is a documented xhtml2pdf hint that the resource
    should be skipped; per upstream issue #827 it is not a guaranteed block
    on its own — ``pisaFileObject`` only rewrites the URI when the callback
    returns a truthy replacement, so a ``None`` return falls through to the
    default network/file resolver. That is why we strip risky tags before
    rendering. Keeping the callback as defense-in-depth catches anything the
    strip pass misses and emits a structured warning so probing leaves a trail.
    """
    if uri.startswith("data:"):
        return uri
    logger.warning(
        "PDF rendering blocked external resource fetch",
        event="pdf_export.external_fetch_blocked",
        data={"uri_prefix": uri[:100]},
    )
    return None


# Tags that can pull external resources or execute code when rendered. The
# markdown library invoked by ``render_markdown_to_html`` does not produce
# these from CommonMark syntax — they only appear when the agent embeds raw
# HTML in the markdown body. Either source is treated as untrusted for the
# purposes of PDF rendering.
_DROP_TAGS = frozenset({"link", "script", "iframe", "object", "embed", "meta", "base", "frame", "frameset"})

# Matches CSS that pulls in external resources. ``url(...)`` covers
# background-images, fonts, list-style images, etc.; ``@import`` covers
# stylesheet chaining. Plain inline declarations (``color: red``,
# ``font-weight: bold``) survive the filter because xhtml2pdf handles them
# locally without network access.
_DANGEROUS_CSS_RE = re.compile(r"\burl\(|@import\b", re.IGNORECASE)


def _strip_dangerous_tags(soup: BeautifulSoup) -> None:
    """Remove tags that can trigger external resource resolution or run code.

    The renderer's ``link_callback`` is the inner fence; this is the outer
    one. The CommonMark renderer does not normally produce these tags from Markdown syntax — they only
    appear when the agent embeds raw HTML in the markdown body. Either
    source is treated as untrusted for the purposes of PDF rendering.
    """
    for tag_name in _DROP_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()


def _strip_external_css(soup: BeautifulSoup) -> None:
    """Drop ``<style>`` blocks and inline ``style=`` values that pull in
    external resources. Inline ``style=`` without ``url(``/``@import``
    (e.g., ``style="color: red"``) survives — the renderer handles those
    locally without network access.
    """
    for style in soup.find_all("style"):
        # ``style.string`` is ``None`` when a tag has multiple text/comment
        # children; ``get_text()`` flattens that case so a split CSS body
        # cannot smuggle ``url(`` past the filter.
        if _DANGEROUS_CSS_RE.search(style.get_text()):
            style.decompose()
    for tag in soup.find_all(style=True):
        value = tag.get("style") or ""
        if isinstance(value, str) and _DANGEROUS_CSS_RE.search(value):
            del tag["style"]


def _rewrite_code_blocks(soup: BeautifulSoup) -> None:
    """Use separate preformatted lines: xhtml2pdf drops a space after an internal newline."""
    for block in soup.find_all("pre"):
        source = block.get_text()
        wrapper = soup.new_tag("div", attrs={"class": "report-code"})
        for line in source.removesuffix("\n").split("\n"):
            rendered_line = soup.new_tag("pre")
            if line:
                rendered_line.string = line
            else:
                # An otherwise empty paragraph has zero height in xhtml2pdf.
                rendered_line.string = "\u00a0"
                rendered_line.append(soup.new_tag("br"))
            wrapper.append(rendered_line)
        block.replace_with(wrapper)


def _detect_image_mime(image_bytes: bytes) -> str:
    """Return the MIME type for an image based on its magic bytes.

    Falls back to ``image/png`` because (a) chart-rendered images are always
    PNG so a wrong fallback there is benign, and (b) xhtml2pdf delegates image
    decoding to Pillow which sniffs magic bytes regardless of the declared
    type — but the declared type still propagates into the embedded PDF
    metadata, so getting it right matters for downstream extractors.
    """
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _rewrite_chart_sentinels(
    soup: BeautifulSoup,
    *,
    chart_specs: list[dict[str, Any] | None],
    image_bytes_by_id: dict[str, bytes],
) -> None:
    """Replace each chart sentinel tag with an ``<img>`` (or placeholder)."""
    for sentinel in soup.find_all(CHART_SENTINEL_TAG):
        raw_index = get_string_attr(sentinel, "data-index")
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            logger.warning(
                "Chart sentinel missing data-index; rendering placeholder",
                event="pdf_export.chart_sentinel_invalid",
            )
            sentinel.replace_with(_placeholder_tag(soup))
            continue

        if index < 0 or index >= len(chart_specs):
            logger.warning(
                "Chart sentinel index out of range; rendering placeholder",
                event="pdf_export.chart_sentinel_out_of_range",
                data={"index": index, "chart_count": len(chart_specs)},
            )
            sentinel.replace_with(_placeholder_tag(soup))
            continue

        spec = chart_specs[index]
        if spec is None:
            sentinel.replace_with(_placeholder_tag(soup))
            continue

        file_id = extract_chart_file_id(spec)
        png_bytes = image_bytes_by_id.get(file_id) if file_id else None
        if not png_bytes:
            sentinel.replace_with(_placeholder_tag(soup))
            continue

        try:
            chart = _chart_block(soup, png_bytes)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            logger.warning(
                "Chart image could not be decoded; rendering placeholder",
                event="pdf_export.chart_image_invalid",
                data={"file_id": file_id, "error_type": type(exc).__name__},
            )
            chart = _placeholder_tag(soup)
        sentinel.replace_with(chart)


def _rewrite_attachment_images(soup: BeautifulSoup, *, image_bytes_by_id: dict[str, bytes]) -> None:
    """Resolve ``attachment://<file_id>`` image src attributes to data URIs.

    Arbitrary external URLs are stripped (same security posture as the DOCX
    path) so xhtml2pdf does not attempt a server-side fetch.
    """
    for img in soup.find_all("img"):
        src = get_string_attr(img, "src")
        file_id = extract_attachment_file_id(src)
        if not file_id:
            if src and not src.startswith("data:"):
                logger.warning(
                    "Skipping <img> with non-attachment src in PDF export; only attachment:// URIs are embedded",
                    event="pdf_export.skipped_external_img",
                    data={"src_prefix": src[:80]},
                )
                img.decompose()
            continue

        image_bytes = image_bytes_by_id.get(file_id) or b""
        if not image_bytes:
            logger.warning(
                "Attachment unavailable for <img> embedding",
                event="pdf_export.attachment_missing",
                data={"file_id": file_id},
            )
            img.decompose()
            continue

        # Attachments can be PNG, JPEG, GIF, or WebP — sniff magic bytes so the
        # data URI carries the right MIME for downstream PDF metadata. Mutate
        # ``src`` in place so any sibling attributes the agent set (``alt``,
        # ``title``, ``width``) survive the rewrite.
        img["src"] = _image_data_uri(image_bytes, mime=_detect_image_mime(image_bytes))


def _placeholder_tag(soup: BeautifulSoup) -> Tag:
    placeholder = soup.new_tag("p")
    placeholder["class"] = "chart-placeholder"
    placeholder.string = CHART_PLACEHOLDER_TEXT
    return placeholder


def _chart_block(soup: BeautifulSoup, png_bytes: bytes) -> Tag:
    """A chart PNG in its own block, scaled to the content width (or height) with its aspect ratio kept."""
    with Image.open(io.BytesIO(png_bytes)) as image:
        pixel_width, pixel_height = image.size
        image.verify()
    scale = min(_CONTENT_WIDTH_PT / pixel_width, _CONTENT_HEIGHT_PT / pixel_height)
    img = _image_tag(soup, png_bytes, mime="image/png")
    # xhtml2pdf reads unitless width/height attributes as CSS pixels (0.75pt each).
    img["width"] = str(round(pixel_width * scale / _PT_PER_CSS_PX))
    img["height"] = str(round(pixel_height * scale / _PT_PER_CSS_PX))
    block = soup.new_tag("div", attrs={"class": "report-chart"})
    block.append(img)
    return block


def _image_tag(soup: BeautifulSoup, image_bytes: bytes, *, mime: str) -> Tag:
    img = soup.new_tag("img")
    img["src"] = _image_data_uri(image_bytes, mime=mime)
    return img


def _image_data_uri(image_bytes: bytes, *, mime: str) -> str:
    """Encode raw image bytes as a base64 ``data:`` URI."""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime};base64,{encoded}"
