"""Shared markdown-to-document helpers used by DOCX and PDF report exports.

Both exports share the same content contract:

* Fenced ``chart`` code blocks carry an ApexCharts JSON spec; when the report
  has been opened in the browser, the spec is augmented with
  ``_rendered_png_file_id`` pointing at an attachment row holding the PNG.
* ``<img src="attachment://<file_id>">`` references in the markdown resolve to
  the same attachment table, so the body text and the chart fences share a
  single resolution pipeline.

This module owns:

* the chart-fence regex and sentinel tag used to round-trip charts through
  ``markdown.markdown()`` without losing positional ordering;
* the constants the SPA uses for the ``attachment://`` URI scheme;
* the concurrent attachment fetcher both exporters call before walking the
  HTML tree.

The exporters layer their format-specific embed semantics on top — python-docx
``Picture`` runs for DOCX, base64 ``data:`` URIs for the PDF path that hands
HTML to xhtml2pdf.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from bs4 import BeautifulSoup  # pyright: ignore[reportPrivateImportUsage]
import markdown

from framework.attachments import fetch_attachment_bytes, get_attachment_metadata
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

CHART_BLOCK_RE = re.compile(r"```chart\s*\n([\s\S]*?)```")
_MARKDOWN_EXTENSIONS = ["tables", "fenced_code"]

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


def replace_chart_blocks_with_sentinels(md_text: str) -> tuple[list[dict[str, Any] | None], str]:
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
        # Leading blank line so markdown treats the sentinel as a block-level
        # element rather than wrapping it inside a paragraph.
        return f'\n\n<{CHART_SENTINEL_TAG} data-index="{idx}"></{CHART_SENTINEL_TAG}>\n\n'

    transformed = CHART_BLOCK_RE.sub(_replace, md_text)
    return specs, transformed


def render_markdown_to_html(md_text: str) -> tuple[list[dict[str, Any] | None], str]:
    """Run the chart-fence replacement + markdown render shared by every exporter.

    Returns ``(chart_specs, html)``. Exporters then walk the HTML and fill in
    chart sentinels + ``attachment://`` images via the shared resolution
    helpers.
    """
    chart_specs, transformed = replace_chart_blocks_with_sentinels(md_text)
    html = markdown.markdown(transformed, extensions=_MARKDOWN_EXTENSIONS)
    return chart_specs, html


def collect_referenced_file_ids(
    chart_specs: list[dict[str, Any] | None],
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


def extract_chart_file_id(spec: dict[str, Any]) -> str | None:
    """Read the ``_rendered_png_file_id`` field off a chart spec."""
    return _normalize_file_id(spec.get("_rendered_png_file_id"))


def extract_attachment_file_id(src: str) -> str | None:
    """Parse an ``attachment://<file_id>`` URI; return the file_id or None."""
    if not src.startswith(ATTACHMENT_URI_PREFIX):
        return None
    return _normalize_file_id(src[len(ATTACHMENT_URI_PREFIX) :])


def _normalize_file_id(value: Any) -> str | None:
    """Return a bounded attachment id suitable for DB lookup."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or not _FILE_ID_RE.fullmatch(normalized):
        if normalized:
            logger.warning(
                "Skipping malformed attachment id in markdown export",
                event="markdown_export.attachment_id_invalid",
                data={"id_prefix": normalized[:32]},
            )
        return None
    return normalized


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

    ordered_ids = sorted(fid for fid in (_normalize_file_id(fid) for fid in file_ids) if fid)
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
        if conversation_id and not await _attachment_allowed_for_conversation(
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

    results = await asyncio.gather(*(_safe_fetch(fid) for fid in ordered_ids))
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
