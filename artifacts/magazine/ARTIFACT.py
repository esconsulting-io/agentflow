from typing import Any

from pydantic import BaseModel, Field

from framework.artifacts import ProgressPhrase, StateAction, artifact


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
    artifact_type="magazine",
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
    export_formats=("html",),
    default_export_format="html",
    new_agent_order=80,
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
    To attach the magazine to an outbound message, call `save_as_file(ref="<art_id>", format="html")` and pass the returned `{file_id, name}` into the message's attachments array.
    To revise: add `id="art_xxx"` attribute.
    """
    html = content.get("html") or ""
    title = content.get("title") or "Magazine"
    preview = ""
    if isinstance(html, str):
        preview = " ".join(html[:500].split())

    return {
        "title": title,
        "subtitle": preview[:80] if preview else None,
        "content_preview": preview[:200] if preview else "",
    }
