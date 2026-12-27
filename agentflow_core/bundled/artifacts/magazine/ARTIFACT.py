from typing import Any

from pydantic import BaseModel, Field

from agentflow_core.artifacts import ProgressPhrase, StateAction, artifact
from agentflow_core.artifacts.preview import html_outline


class MagazineContent(BaseModel):
    html: str = Field(description="Complete self-contained HTML document rendered in the magazine iframe.")
    title: str | None = Field(default=None, description="Optional title extracted from the HTML document.")


MAGAZINE_PROGRESS_UPDATES = (
    ProgressPhrase(phase="cover", status="Designing"),
    ProgressPhrase(phase="layout", status="Formatting"),
)


@artifact(
    name="magazine",
    label="Magazine",
    icon="article",
    default_status="Ready",
    in_progress_status="Designing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=MagazineContent,
    display_mode="inline",
    stream_progress=True,
    stream_result=False,
    progress_updates=MAGAZINE_PROGRESS_UPDATES,
    progress_update_interval_bytes=1600,
    export_formats=("html", "pdf"),
    default_export_format="html",
    description="A rich, self-contained HTML magazine rendered inline as a durable artifact. Emit <magazine> for editorial layouts and visual presentations; not for short answers or simple tables.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Magazine:**
    `<magazine><!DOCTYPE html><html>...</html></magazine>`
    Required: a complete, self-contained HTML document inside the `magazine` tag.
    Use for rich editorial layouts and visual presentations.
    The HTML renders in an isolated iframe with full CSS support.
    Write finished editorial copy. Open with a short headline and the lead visual. Put supporting numbers
    and narrative below. Use a single continuous page with responsive gutters, clear type hierarchy and
    a full-width illustration where requested. The reader supplies the frame, toolbar and document title.
    Avoid nested cards, decorative side stripes, repeated titles or metrics, generic captions and labels like
    "Cover headline". Never print authoring instructions, layout notes, viewport sizes or print settings.
    For narrow screens stack the content, wrap long headings and keep the main visual in the first screen.
    Preserve the requested title and supplied facts. Do not invent reporting periods, lifecycle stages,
    causes, trends, thresholds, or forecasts. Label recommendations as proposed actions rather than facts.
    Responsive layouts must keep every supplied field and chart label readable: reflow or use a contained
    horizontal scroll region for tables; never hide columns or shorten factual labels on small screens.
    Do not use this for short inline answers or simple tables.
    HTML preserves interactivity. PDF export uses the authored print CSS without running JavaScript. For slide decks, include an explicit @page size, print layouts and a page break after each slide; embed required assets or use public HTTPS URLs.
    To revise: read it with `read_artifact`, then call `update_artifact` with its id and the returned `content_hash`.
    """
    html = content.get("html") or ""
    title = content.get("title") or "Magazine"
    preview, facts = html_outline(html)

    return {
        "title": title,
        "subtitle": facts if preview else None,
        "preview": preview,
    }
