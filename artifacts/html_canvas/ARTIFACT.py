from typing import Any

from pydantic import BaseModel, Field

from artifacts.html_canvas.progress import HTML_CANVAS_PROGRESS_UPDATES
from framework.artifacts import StateAction, artifact


class HtmlCanvasContent(BaseModel):
    title: str = Field(default="HTML Canvas", description="Short display title for the HTML canvas.")
    html: str = Field(description="Complete self-contained HTML document with inline CSS/SVG and no scripts.")
    source_summary: str | None = Field(default=None, description="Optional summary of the content or data source.")


@artifact(
    artifact_type="html_canvas",
    label="HTML Canvas",
    icon="code_bracket",
    default_status="Ready",
    in_progress_status="Designing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=HtmlCanvasContent,
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    stream_progress=True,
    stream_result=False,
    progress_updates=HTML_CANVAS_PROGRESS_UPDATES,
    export_formats=("html",),
    default_export_format="html",
    new_agent_order=70,
    description="A self-contained visual HTML document rendered inline in a restricted sandbox. Supports HTML/CSS/SVG presentation and native disclosure, but no scripts, inputs, forms, or event handlers. Filters, sliders, and data-changing interactions require supported application components; do not simulate them with decorative controls. Load the spec for the tag structure.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**HTML Canvas:**
    A self-contained HTML visual rendered inline in the chat. This is an artifact
    type, not the JavaScript HTML Canvas API. For charts, draw bars, labels, axes,
    and grid lines with inline SVG and CSS; no chart library or script is needed.

    Use for HTML/CSS/SVG presentation and native disclosure. Scripts, inputs, forms,
    and event handlers are prohibited. If requested interactions require them,
    explain the unsupported behavior before offering a static alternative; never
    present decorative labels as working filters or scenario controls.

    Emit the complete document in the required `html` field, alongside an optional
    `title` and `source_summary`. Do not substitute `content`, `body`, or `code`
    for `html`. A minimal valid chart is:

    <html_canvas><title>Locations</title><html><!DOCTYPE html><html lang="en">
    <head><meta charset="utf-8"><title>Locations</title>
    <style>body{margin:0;font-family:sans-serif}svg{width:100%;height:auto}</style></head>
    <body><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 140"
    role="img" aria-label="Location A: 95">
    <line x1="20" y1="30" x2="220" y2="30" stroke="#ddd" stroke-dasharray="4 4"/>
    <rect x="80" y="35" width="40" height="80" fill="#7c3aed"/>
    <text x="100" y="25" text-anchor="middle">95</text>
    <text x="100" y="135" text-anchor="middle">Location A</text>
    </svg></body></html></html></html_canvas>

    The sandbox rejects scripts (including Chart.js/D3), inline event handlers,
    forms and inputs, iframes, embeds, objects, navigation links, external images,
    remote or relative CSS url(), CSS @import, and meta http-equiv. Use inline CSS,
    SVG, text, and embedded data images; Google Fonts stylesheet/preconnect links
    are the only allowed external links. Keep the document below 512 KiB.

    If create_html_canvas is available, it can create the artifact and return its
    ID; present that ID with <artifact ref="RETURNED_ID" />. Otherwise author the
    tag directly using the contract above. Do not require a creator-only skill
    when that tool is unavailable. Never claim a rejected canvas was rendered.

    To attach the canvas to an outbound message, call `save_as_file(ref="<art_id>", format="html")` and pass the returned `{file_id, name}` into the message's attachments array.
    To revise: add `id="art_xxx"` attribute.
    """
    title = str(content.get("title") or "HTML Canvas").strip() or "HTML Canvas"
    source_summary = content.get("source_summary")
    html = content.get("html") or ""
    preview = " ".join(html[:500].split()) if isinstance(html, str) else ""
    return {
        "title": title,
        "subtitle": source_summary if isinstance(source_summary, str) and source_summary.strip() else preview[:80],
        "content_preview": preview[:200],
    }
