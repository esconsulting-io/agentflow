from typing import Any

from pydantic import BaseModel, Field

from framework.artifacts import ProgressPhrase, StateAction, artifact
from framework.artifacts.preview import html_outline


class MagazineContent(BaseModel):
    html: str = Field(description="Complete self-contained HTML document rendered in the magazine iframe.")
    title: str | None = Field(default=None, description="Optional title extracted from the HTML document.")


MAGAZINE_PROGRESS_UPDATES = (
    ProgressPhrase(phase="cover", status="Choosing the cover energy..."),
    ProgressPhrase(phase="pull_quotes", status="Setting the pull quotes just so..."),
    ProgressPhrase(phase="feature_spread", status="Laying out the feature spread..."),
    ProgressPhrase(phase="headline", status="Giving the headline a little sparkle..."),
    ProgressPhrase(phase="captions", status="Threading captions into place..."),
    ProgressPhrase(phase="masthead", status="Dusting off the masthead..."),
    ProgressPhrase(phase="polish", status="Sending the layout through glam..."),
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
    auto_open="never",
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
    Preserve the requested title and supplied facts. Do not invent reporting periods, lifecycle stages,
    causes, trends, thresholds, or forecasts. Label recommendations as proposed actions rather than facts.
    Responsive layouts must keep every supplied field and chart label readable: reflow or use a contained
    horizontal scroll region for tables; never hide columns or shorten factual labels on small screens.
    Do not use this for short inline answers or simple tables.
    To attach the magazine to an outbound message, call `save_as_file(ref="<art_id>", format="pdf")` for a static printable document or `format="html"` for the interactive version, then pass the returned file_id to the message tool.
    PDF export uses the authored print CSS without running JavaScript. For slide decks, include an explicit @page size, print layouts and a page break after each slide; embed required assets or use public HTTPS URLs.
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
