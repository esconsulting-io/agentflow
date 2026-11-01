from textwrap import shorten
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import StateAction, artifact
from framework.services.markdown_render import render_markdown_to_text


class ReportContent(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str = Field(default="Report", description="Display title for the report.")
    content: str = Field(description="Markdown body of the report.")


@artifact(
    artifact_type="report",
    label="Report",
    icon="description",
    default_status="Ready",
    in_progress_status="Writing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=ReportContent,
    export_formats=("docx", "pdf"),
    default_export_format="docx",
    new_agent_order=120,
    description="A standalone Markdown document the user can read, edit, and download. Emit <report> when the user wants a report, analysis, or structured document to review or export — not for short inline answers; load the spec for the Markdown and chart contract.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Report:**
    `<report><title>...</title><content>...markdown...</content></report>`
    Required: title, content.
    Preserve supplied facts, values, dates, and chart labels exactly. Do not invent account activity, causes,
    health thresholds, or trends. Distinguish proposed next steps from observed facts; label assumptions explicitly.
    The `content` field is full Markdown — use headings, lists, tables, bold/italic, code blocks, and images via `![alt](url)`.
    Do NOT repeat the title as the first heading inside `content` — the title is already displayed separately above the document body.
    Do NOT use `<cite>`, `<mention>`, or any other XML tags inside report content — the report renderer only supports Markdown. For source references, use markdown links: `[Source Title](url)`.
    For charts, embed a fenced code block with language `chart` containing a JSON object: `{"type":"bar","series":[...],"categories":[...]}`.
    Place `chart` fences at the top level of the Markdown, never inside a list or block quote — a nested fence renders as a plain code block.
    Use this when the user asks for a report, summary document, analysis, or any structured document meant for reading or export.
    Do not use this for short inline answers — use it only when the user wants a standalone document they can review, edit, and download.
    To attach the report to an outbound message, call `save_as_file(ref="<art_id>", format="docx")` (or `format="pdf"`) and pass the returned `{file_id, name}` into the message's attachments array.
    To revise: add `id="art_xxx"` attribute.
    """
    body = content.get("content") or ""
    title = content.get("title") or "Untitled report"
    preview = render_markdown_to_text(body) if isinstance(body, str) else ""
    return {
        "title": title,
        "subtitle": shorten(preview, width=80, placeholder="…") if preview else None,
        "content_preview": shorten(preview, width=200, placeholder="…"),
    }
