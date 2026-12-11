"""Shared Markdown rendering for report previews and DOCX/PDF exports.

Both exports share the same content contract:

* Fenced ``chart`` code blocks carry an ApexCharts JSON spec; when the report
  has been opened in the browser, the spec is augmented with
  ``_rendered_png_file_id`` pointing at an attachment row holding the PNG.
* ``<img src="attachment://<file_id>">`` references in the markdown resolve to
  the same attachment table, so the body text and the chart fences share a
  single resolution pipeline.

This module owns:

* CommonMark parsing with tables, matching the SPA's core list and code semantics;
* plain-text excerpts that preserve inline punctuation and literal values;
* document-level chart fences and sentinel tags used to preserve positional ordering;
* the constants the SPA uses for the ``attachment://`` URI scheme;
* the concurrent attachment fetcher both exporters call before walking the
  HTML tree.

The exporters layer their format-specific embed semantics on top — python-docx
``Picture`` runs for DOCX, base64 ``data:`` URIs for the PDF path that hands
HTML to xhtml2pdf.
"""

from __future__ import annotations

from collections.abc import Sequence
import json
import re
from typing import Any

from bs4 import BeautifulSoup  # pyright: ignore[reportPrivateImportUsage]
from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict
from mdit_py_plugins.footnote import footnote_plugin

from framework.attachments import fetch_attachment_bytes, get_attachment_metadata
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import bounded_gather
from framework.utils.json_types import JsonObject

logger = get_logger()

_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable("table").use(footnote_plugin)

# A chart sentinel inserted in place of each chart fence before HTML conversion
# so the per-format embed routine has a stable element to swap out. Markdown
# passes arbitrary HTML through, and BeautifulSoup hands the sentinel back as
# a Tag object the exporter can match on.
CHART_SENTINEL_TAG = "agentflow-chart"

# URI scheme the SPA uses to mark an ``<img src=>`` as a reference to an
# attachment file_id rather than an external URL. Server-side renderers
# resolve these to embedded image bytes; arbitrary external URLs are skipped
# (we do not fetch arbitrary URLs from a server-side rendering pipeline -
# that is a security surface).
ATTACHMENT_URI_PREFIX = "attachment://"
MAX_EMBEDDED_IMAGE_FETCHES = 24
MAX_EMBEDDED_IMAGE_BYTES = 8 * 1024 * 1024
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

CHART_PLACEHOLDER_TEXT = (
    "[Chart preview not available - open this report in the browser to populate before re-exporting.]"
)
IMAGE_PLACEHOLDER_TEXT = "[Image preview not available - embedded attachment was missing or unsupported.]"


def _render_chart_fence(
    renderer: RendererHTML, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
) -> str:
    token = tokens[index]
    if token.level != 0 or token.info.strip() != "chart":
        return renderer.fence(tokens, index, options, env)

    try:
        parsed = json.loads(token.content)
        spec = parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        spec = None
    specs = env["chart_specs"]
    chart_index = len(specs)
    specs.append(spec)
    return f'<{CHART_SENTINEL_TAG} data-index="{chart_index}"></{CHART_SENTINEL_TAG}>\n'


_MARKDOWN.add_render_rule("fence", _render_chart_fence)


def _render_markdown_list(
    renderer: RendererHTML, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
) -> str:
    tokens[index].attrSet("data-report-list", "markdown")
    return renderer.renderToken(tokens, index, options, env)


_MARKDOWN.add_render_rule("ordered_list_open", _render_markdown_list)
_MARKDOWN.add_render_rule("bullet_list_open", _render_markdown_list)


def render_markdown_to_html(md_text: str) -> tuple[list[JsonObject | None], str]:
    """Parse one document, preserving literal examples and document-wide references.

    Document-level chart fences render as sentinels for each exporter's image
    walker. Per-render state keeps concurrent exports' chart indices isolated.
    """
    chart_specs: list[JsonObject | None] = []
    html = _MARKDOWN.render(md_text, {"chart_specs": chart_specs})
    return chart_specs, html


def chart_fences(md_text: str) -> list[Token]:
    """The document-level ``chart`` fences, in order, exactly as ``render_markdown_to_html`` extracts them."""
    return [
        token
        for token in _MARKDOWN.parse(md_text, {})
        if token.type == "fence" and token.level == 0 and token.info.strip() == "chart"
    ]


def render_markdown_to_text(md_text: str) -> str:
    """Extract visible preview text using the document's Markdown grammar."""
    _, html = render_markdown_to_html(md_text)
    soup = BeautifulSoup(html, "html.parser")
    for hidden in soup.find_all(["script", "style", CHART_SENTINEL_TAG]):
        hidden.decompose()
    for image in soup.find_all("img"):
        image.replace_with(get_string_attr(image, "alt") or "")
    for block in soup.find_all(["p", "div", "li", "th", "td", "br", "pre", "h1", "h2", "h3", "h4", "h5", "h6"]):
        block.append(" ")
    return " ".join(soup.get_text().split())


def collect_referenced_file_ids(
    chart_specs: list[JsonObject | None],
    soup: BeautifulSoup,
) -> set[str]:
    """Collect every attachment file_id referenced by chart specs or img tags."""
    ids: set[str] = set()

    for spec in chart_specs:
        if not spec:
            continue
        file_id = extract_chart_file_id(spec)
        if file_id:
            ids.add(file_id)

    for img in soup.find_all("img"):
        src = get_string_attr(img, "src")
        file_id = extract_attachment_file_id(src)
        if file_id:
            ids.add(file_id)

    return ids


def extract_chart_file_id(spec: JsonObject) -> str | None:
    """Read the ``_rendered_png_file_id`` field off a chart spec."""
    return _validate_file_id(spec.get("_rendered_png_file_id"))


def extract_attachment_file_id(src: str) -> str | None:
    """Parse an ``attachment://<file_id>`` URI; return the file_id or None."""
    if not src.startswith(ATTACHMENT_URI_PREFIX):
        return None
    return _validate_file_id(src[len(ATTACHMENT_URI_PREFIX) :])


def _validate_file_id(value: Any) -> str | None:
    """Return a bounded exact attachment id suitable for DB lookup."""
    if not isinstance(value, str):
        return None
    if not value or not _FILE_ID_RE.fullmatch(value):
        if value:
            logger.warning(
                "Skipping malformed attachment id in markdown export",
                event="markdown_export.attachment_id_invalid",
                data={"id_prefix": value[:32]},
            )
        return None
    return value


def get_string_attr(tag: Any, name: str, default: str = "") -> str:
    """Return a tag attribute as a plain string.

    BeautifulSoup types attribute values as ``_AttributeValue`` (which can be a
    list for multi-valued attrs like ``class``). For attributes we know are
    single-valued (``src``, ``href``), this normalizes to a clean ``str`` so
    type checkers don't flag downstream string operations.
    """
    value = tag.get(name)
    if isinstance(value, str):
        return value
    return default


async def fetch_image_bytes_concurrent(
    file_ids: set[str],
    *,
    tenant: str | None,
    conversation_id: str | None = None,
    max_images: int = MAX_EMBEDDED_IMAGE_FETCHES,
    max_image_bytes: int | None = None,
) -> dict[str, bytes]:
    """Fetch every referenced attachment in parallel; missing files map to ``b""``.

    A missing file (FileNotFoundError) is treated as a soft failure so the rest
    of the document still renders. Attachments outside the requested
    conversation, non-image payloads, oversize images, and references past the
    fetch cap are also soft failures so DOCX/PDF exports render placeholders.
    Hard errors (e.g. tenant context missing, S3 misconfigured) propagate so
    the caller surfaces a 500.
    """
    if not file_ids:
        return {}

    ordered_ids = sorted(fid for fid in (_validate_file_id(fid) for fid in file_ids) if fid)
    if max_images <= 0:
        return {}
    if len(ordered_ids) > max_images:
        logger.warning(
            "Too many embedded image attachments in markdown export; applying fetch cap",
            event="markdown_export.image_fetch_cap",
            data={"requested": len(ordered_ids), "cap": max_images},
        )
        ordered_ids = ordered_ids[:max_images]

    size_limit = max_image_bytes if max_image_bytes is not None else MAX_EMBEDDED_IMAGE_BYTES

    async def _safe_fetch(fid: str) -> tuple[str, bytes]:
        if not conversation_id or not await _attachment_allowed_for_conversation(
            fid,
            tenant=tenant,
            conversation_id=conversation_id,
            max_image_bytes=size_limit,
        ):
            return fid, b""

        try:
            content = await fetch_attachment_bytes(fid, tenant=tenant)
        except FileNotFoundError:
            logger.warning(
                "Attachment not found while embedding into export; rendering placeholder",
                event="markdown_export.attachment_missing",
                data={"file_id": fid},
            )
            return fid, b""

        if len(content) > size_limit:
            logger.warning(
                "Attachment image too large while embedding into export; rendering placeholder",
                event="markdown_export.attachment_too_large",
                data={"file_id": fid, "size": len(content), "limit": size_limit},
            )
            return fid, b""
        if not _is_supported_image_bytes(content):
            logger.warning(
                "Attachment is not a supported image while embedding into export; rendering placeholder",
                event="markdown_export.attachment_unsupported_image",
                data={"file_id": fid},
            )
            return fid, b""
        return fid, content

    results = await bounded_gather(*(_safe_fetch(fid) for fid in ordered_ids))
    return dict(results)


async def _attachment_allowed_for_conversation(
    file_id: str,
    *,
    tenant: str | None,
    conversation_id: str,
    max_image_bytes: int,
) -> bool:
    """Validate attachment metadata before downloading image bytes."""
    metadata = await get_attachment_metadata(file_id, tenant=tenant)
    if not metadata:
        logger.warning(
            "Attachment metadata not found while embedding into export; rendering placeholder",
            event="markdown_export.attachment_metadata_missing",
            data={"file_id": file_id},
        )
        return False

    if metadata.get("conversation_id") != conversation_id:
        logger.warning(
            "Attachment outside report conversation while embedding into export; rendering placeholder",
            event="markdown_export.attachment_conversation_mismatch",
            data={"file_id": file_id},
        )
        return False

    file_size = metadata.get("file_size")
    if isinstance(file_size, int) and not isinstance(file_size, bool) and file_size > max_image_bytes:
        logger.warning(
            "Attachment image too large by metadata while embedding into export; rendering placeholder",
            event="markdown_export.attachment_too_large_metadata",
            data={"file_id": file_id, "size": file_size, "limit": max_image_bytes},
        )
        return False

    return True


def _is_supported_image_bytes(image_bytes: bytes) -> bool:
    """Return True for common browser-rendered/user-uploaded image formats."""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return True
    if image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return True
    return len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP"
