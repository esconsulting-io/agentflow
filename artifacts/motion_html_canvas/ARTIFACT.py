from typing import Any, Literal

from pydantic import BaseModel, Field

from artifacts.motion_html_canvas.progress import MOTION_HTML_CANVAS_PROGRESS_UPDATES
from framework.artifacts import StateAction, artifact
from framework.artifacts.html_safety import MAX_MOTION_DURATION_SECONDS
from framework.artifacts.preview import html_outline


class MotionHtmlCanvasContent(BaseModel):
    title: str = Field(default="Motion Canvas", description="Short display title for the motion canvas.")
    html: str = Field(description="Complete self-contained HTML document rendered in a sandboxed iframe.")
    duration_seconds: float = Field(
        gt=0, le=MAX_MOTION_DURATION_SECONDS, description="Total playback duration in seconds."
    )
    aspect_ratio: Literal["16:9", "1:1", "9:16"] = Field(default="16:9", description="Stage aspect ratio.")
    frame_count: int = Field(ge=1, description="Number of timed frames in the deck.")
    source_summary: str | None = Field(default=None, description="Optional summary of the content or data source.")


@artifact(
    required_skills=("motion-html-canvas",),
    name="motion_html_canvas",
    label="Motion Canvas",
    icon="film",
    default_status="Ready",
    in_progress_status="Designing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=MotionHtmlCanvasContent,
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    stream_progress=True,
    stream_result=False,
    progress_updates=MOTION_HTML_CANVAS_PROGRESS_UPDATES,
    export_formats=("html",),
    default_export_format="html",
    description="A timed, frame-based HTML motion artifact rendered inline. Emit <motion_html_canvas> when the user wants an animated or timed HTML canvas; load the spec for the frame structure.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Motion Canvas:**
    `<motion_html_canvas><title>...</title><html>...complete HTML document with timed frames...</html></motion_html_canvas>`
    A timed, frame-based HTML motion artifact rendered inline.
    To attach the canvas to an outbound message, call `save_as_file(ref="<art_id>", format="html")` and pass the returned `{file_id, name}` into the message's attachments array.
    To revise: read it with `read_artifact`, then call `update_artifact` with its id and the returned `content_hash`.
    """
    title = str(content.get("title") or "Motion Canvas").strip() or "Motion Canvas"
    duration = content.get("duration_seconds")
    frame_count = content.get("frame_count")
    aspect_ratio = content.get("aspect_ratio") or "16:9"
    bits: list[str] = []
    if isinstance(duration, int | float):
        bits.append(f"{duration:g}s")
    if isinstance(frame_count, int):
        bits.append(f"{frame_count} frame{'s' if frame_count != 1 else ''}")
    bits.append(str(aspect_ratio))
    return {
        "title": title,
        "subtitle": " · ".join(bits),
        "duration_seconds": duration,
        "frame_count": frame_count,
        "preview": html_outline(content.get("html"))[0],
    }
