"""Resolve a rendered chart capture for HTML export."""

from typing import Any

from agentflow_core import attachments
from agentflow_core.artifacts.html_charts import (
    HTML_CHART_RENDERER_VERSION,
    MAX_RENDERED_HTML_BYTES,
    html_chart_source_hash,
    validate_html_chart_slots,
)
from agentflow_core.artifacts.html_safety import validate_html_canvas_document


async def html_canvas_export_source(html: str, state: dict[str, Any], *, conversation_id: str, tenant: str) -> str:
    """Require a capture of this exact source, never export empty slots or an older chart."""
    if not validate_html_chart_slots(html):
        return html
    capture = state.get("html_chart_export")
    if (
        not isinstance(capture, dict)
        or capture.get("source_hash") != html_chart_source_hash(html)
        or capture.get("renderer_version") != HTML_CHART_RENDERER_VERSION
    ):
        raise ValueError(
            "Open this HTML canvas in the app and wait for its charts to finish rendering before exporting."
        )

    file_id = capture.get("file_id")
    if not isinstance(file_id, str):
        raise ValueError("HTML canvas export is missing its rendered file.")
    metadata = await attachments.get_attachment_metadata(file_id, tenant=tenant)
    if not metadata or metadata.get("conversation_id") != conversation_id or metadata.get("file_type") != ".html":
        raise ValueError("HTML canvas export file is unavailable in this conversation.")
    rendered = (await attachments.fetch_attachment_bytes(file_id, tenant=tenant)).decode("utf-8")
    validate_html_canvas_document(rendered, max_bytes=MAX_RENDERED_HTML_BYTES)
    if validate_html_chart_slots(rendered):
        raise ValueError("HTML canvas export still contains unrendered chart slots.")
    return rendered
