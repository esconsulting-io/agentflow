from typing import Any

from pydantic import BaseModel, Field

from artifacts.html_canvas.progress import HTML_CANVAS_PROGRESS_UPDATES
from framework.artifacts import StateAction, artifact
from framework.artifacts.html_charts import HTML_CHART_GUIDANCE
from framework.artifacts.html_safety import HTML_CANVAS_CAPABILITIES, HTML_SANDBOX_CONTRACT
from framework.artifacts.preview import html_outline


class HtmlCanvasContent(BaseModel):
    title: str = Field(default="HTML Canvas", description="Short display title for the HTML canvas.")
    html: str = Field(description="Complete self-contained HTML document that follows the sandbox contract.")
    source_summary: str | None = Field(default=None, description="Optional summary of the content or data source.")


HTML_CANVAS_SPEC = f"""**HTML Canvas:**
A self-contained HTML visual rendered inline in the chat. This is an artifact
type, not the JavaScript HTML Canvas API. Numeric charts use native chart slots.

Use for HTML/CSS/SVG presentation and native interaction.
{HTML_CANVAS_CAPABILITIES}
If a requested interaction needs anything the sandbox contract below forbids, explain
the unsupported behavior before offering a static alternative; never present
decorative labels as working filters or scenario controls.

Emit the complete document in the required `html` field, alongside an optional
`title` and `source_summary`. Do not substitute `content`, `body`, or `code`
for `html`.

Sandbox contract (the canvas is rejected when it is violated):
{HTML_SANDBOX_CONTRACT}

Native chart contract:
{HTML_CHART_GUIDANCE}
Server-side save_as_file requires opening the canvas to finish its chart rendering first.

If create_html_canvas is available, it can create the artifact and return its
ID; present that ID with <artifact ref="RETURNED_ID" />. Otherwise author the
tag directly using the contract above. Do not require a creator-only skill
when that tool is unavailable. Never claim a rejected canvas was rendered.

To attach the canvas to an outbound message, call `save_as_file(ref="<art_id>", format="html")` and pass the returned `{{file_id, name}}` into the message's attachments array.
To revise: read it with `read_artifact`, then call `update_artifact` with its id and the returned `content_hash`.
"""


@artifact(
    required_skills=("html-canvas",),
    name="html_canvas",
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
    description=(
        "A self-contained visual HTML document rendered inline in a restricted sandbox. "
        f"{HTML_CANVAS_CAPABILITIES} Data-changing interactions require supported application components; "
        "do not simulate them with decorative controls. Load the spec for the tag structure."
    ),
    spec=HTML_CANVAS_SPEC,
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    title = str(content.get("title") or "HTML Canvas").strip() or "HTML Canvas"
    source_summary = content.get("source_summary")
    preview, facts = html_outline(content.get("html"))
    return {
        "title": title,
        "subtitle": source_summary if isinstance(source_summary, str) and source_summary.strip() else facts,
        "preview": preview,
    }
