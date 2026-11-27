from typing import Any, Literal

from pydantic import BaseModel, Field

from artifacts.motion_html_canvas.progress import MOTION_HTML_CANVAS_PROGRESS_UPDATES
from framework.artifacts import StateAction, artifact
from framework.artifacts.html_safety import (
    HTML_SANDBOX_CONTRACT,
    MAX_MOTION_DURATION_SECONDS,
    MOTION_HTML_CONTRACT,
)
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


MOTION_HTML_CANVAS_SPEC = f"""**Motion Canvas:**
A timed, frame-based HTML document rendered inline with play, pause, and scrub
controls. The AgentFlow UI injects the playback runtime; do not write one.

Author the motion canvas in your response as one complete tag:
`<motion_html_canvas><title>...</title><aspect_ratio>16:9</aspect_ratio><duration_seconds>30</duration_seconds><frame_count>4</frame_count><html><!DOCTYPE html>...</html></motion_html_canvas>`
`aspect_ratio` is one of 16:9, 1:1, 9:16. `duration_seconds` is the sum of the
frames' data-duration values and `frame_count` the number of frames; the server
recomputes both from the document. `source_summary` is optional.

Motion contract (the canvas is rejected when it is violated):
{MOTION_HTML_CONTRACT}
The runtime sets data-active="true" on the visible frame, and data-progress (0-1)
and data-frame-index on the data-motion-canvas root. Style inactive frames hidden
or inert and each active frame complete on its own.

Stage: a fixed stage at the chosen aspect ratio that the player scales. Use 2-8
frames with one idea each and big readable type, and include
prefers-reduced-motion handling. For the full design and story rules, load the
`motion-html-canvas` skill before the first motion canvas in a conversation.

Sandbox contract:
{HTML_SANDBOX_CONTRACT}

The server validates the document when the tag closes; a violation comes back
as validation feedback to correct. Never claim a rejected canvas was rendered.

To attach the canvas to an outbound message, call `save_as_file(ref="<art_id>", format="html")` and pass the returned `{{file_id, name}}` into the message's attachments array.
To revise: read it with `read_artifact`, then call `update_artifact` with its id and the returned `content_hash`.
"""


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
    spec=MOTION_HTML_CANVAS_SPEC,
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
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
