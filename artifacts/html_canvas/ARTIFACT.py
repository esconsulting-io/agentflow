from typing import Any

from pydantic import BaseModel, Field

from artifacts.html_canvas.progress import HTML_CANVAS_PROGRESS_UPDATES
from framework.artifacts import StateAction, artifact


class HtmlCanvasContent(BaseModel):
    title: str = Field(default="HTML Canvas", description="Short display title for the HTML canvas.")
    html: str = Field(description="Complete self-contained HTML document rendered in a sandboxed iframe.")
    source_summary: str | None = Field(default=None, description="Optional summary of the content or data source.")


@artifact(
    required_skills=("html-canvas",),
    required_by_tools=("create_html_canvas",),
    required_by_skills=("html-canvas",),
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
    description="A general-purpose sandboxed HTML document rendered inline in the chat. Emit <html_canvas> when the user wants custom interactive or visual HTML; load the spec for the tag structure.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**HTML Canvas:**
    `<html_canvas><title>...</title><html>...complete HTML document...</html></html_canvas>`
    A general-purpose sandboxed HTML artifact rendered inline in the chat.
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
