from textwrap import shorten
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from framework.artifacts import ArtifactViewDefinition, EditableContentView, StateAction, artifact
from framework.artifacts.authored_content import AuthoredArtifactContent
from framework.artifacts.generation_errors import AuthoredArtifactValidationError
from framework.artifacts.report_charts import (
    ReportChartError,
    elide_chart_rows,
    prepare_report_charts,
    restore_chart_rows,
    validate_report_charts,
)
from framework.artifacts.specs import PREVIOUS_CONTENT_CONTEXT_KEY
from framework.services.markdown_render import render_markdown_to_html, render_markdown_to_text


class ReportContent(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str = Field(default="Report", description="Display title for the report.")
    content: str = Field(description="Markdown body of the report.")

    @field_validator("content")
    @classmethod
    def validate_charts(cls, content: str, info: ValidationInfo) -> str:
        if not isinstance(info.context, dict) or PREVIOUS_CONTENT_CONTEXT_KEY not in info.context:
            raise RuntimeError("Report content is validated through normalize_artifact_content")
        previous = info.context[PREVIOUS_CONTENT_CONTEXT_KEY]
        saved = previous.get("content") if isinstance(previous, dict) else None
        validate_report_charts(content, saved_markdown=saved if isinstance(saved, str) else None)
        return content


async def _prepare_authored(
    content: dict[str, Any], previous: dict[str, Any] | None, author: AuthoredArtifactContent
) -> dict[str, Any]:
    """Snapshot each authored chart fence's data into the Markdown body."""
    if not isinstance(content.get("content"), str):
        return content
    previous_markdown = previous.get("content") if previous is not None else None
    try:
        return {
            **content,
            "content": await prepare_report_charts(
                author.conversation_id,
                content["content"],
                previous_markdown=previous_markdown if isinstance(previous_markdown, str) else None,
            ),
        }
    except ReportChartError as exc:
        raise AuthoredArtifactValidationError(str(exc)) from exc


def _editable_view(content: dict[str, Any]) -> dict[str, Any]:
    """Chart rows stay in the saved document, out of the agent's context."""
    body = content.get("content")
    if isinstance(body, str):
        return {**content, "content": elide_chart_rows(body)}
    return content


def _restore_edit(saved: dict[str, Any], edited: dict[str, Any]) -> dict[str, Any]:
    """Restore the chart rows the editable view elided."""
    saved_body, edited_body = saved.get("content"), edited.get("content")
    if isinstance(saved_body, str) and isinstance(edited_body, str):
        return {**edited, "content": restore_chart_rows(saved_body, edited_body)}
    return edited


def _view_definition(content: dict[str, Any]) -> ArtifactViewDefinition:
    """Each rendered chart in the Markdown body is a view-controllable visual."""
    charts, _html = render_markdown_to_html(content["content"])
    return ArtifactViewDefinition(
        definition=content["content"],
        maps={},
        visuals={
            f"chart-{index}": ("Chart", chart.get("title") or f"Chart {index + 1}")
            for index, chart in enumerate(chart for chart in charts if chart is not None)
        },
    )


@artifact(
    required_skills=("report-preparation",),
    name="report",
    label="Report",
    icon="description",
    default_status="Ready",
    in_progress_status="Writing",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=ReportContent,
    authored_content_preparer=_prepare_authored,
    editable_content_view=EditableContentView(project=_editable_view, restore=_restore_edit),
    view_definition=_view_definition,
    export_formats=("docx", "pdf"),
    default_export_format="docx",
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
    For charts, embed a fenced code block with language `chart` holding one JSON object: a chat chart tag written
    as JSON. `type` is line, bar, donut, scatter, bubble or heatmap (an area chart is `line`, which shades its
    area; a pie is `donut`; radar is not available, so use a grouped bar); add an optional `title` and exactly the
    attributes that tag accepts (label_key, series, group_key, stacked, horizontal, value_format, currency, bands,
    annotations, ...) as JSON values (arrays and booleans, not strings). One data source: `"ref":"cr_…"` binds a
    tool dataset (saving the report snapshots its rows), or `"rows":[...]` for small data you authored. At most
    2,000 rows; reports have no density mode, so aggregate long series in the tool first. For a forecast, bind the
    forecast_timeseries result with the `report_chart` from its summary, as-is apart from title and formatting.
    A line series may set `dash_length` to a finite nonnegative number for comparison styling; omit it for a solid
    line. Do not combine it with `role`: actual/forecast roles keep their built-in solid/dashed styles. Preserve
    every comparison series and its line style when editing an existing chart. Do not author ApexCharts `options`.
    Annotate only with events, causes and targets the user or a tool gave; describe peaks and dips by when and how
    much, never with drivers you were not told.
    Line/bar annotations have at most 12 entries: {"type":"event","at":"AXIS_VALUE","label":"TEXT"},
    {"type":"range","from":"START","to":"END","label":"TEXT"}, or
    {"type":"target","value":NUMBER,"label":"TEXT"}. Event/range may also have detail (at most 160 characters);
    labels are plain text of 1–40 characters. Date positions lie within the source range and use the same offset
    form as the axis; category positions name existing label_key values. A range starts before it ends. Targets
    lie within the observed value range extended by half its span (or half the equal value, at least 0.5).
    Forecast bands are 1–3 {"for":"FORECAST_KEY","lower":"LOW_COLUMN","upper":"HIGH_COLUMN","label":"80% interval"}
    objects. Preserve actual/forecast roles and every declared interval: lower<=forecast<=upper, null bounds exactly
    where forecast is null, wider bands contain narrower ones, and forecast begins at the last actual value.
    Preserve the tool note (model/holdout error) and partial-period metadata. Never invent forecasts or intervals.
    ```chart
    {"type":"line","ref":"cr_0123456789ab","title":"Weekly revenue","label_key":"period",
     "series":[{"key":"revenue","label":"Revenue"}],"value_format":"currency","currency":"USD",
     "annotations":[{"type":"event","at":"2025-06-02","label":"Checkout outage"}]}
    ```
    Place `chart` fences at the top level of the Markdown, never inside a list or block quote — a nested fence renders as a plain code block.
    Use this when the user asks for a report, summary document, analysis, or any structured document meant for reading or export.
    Do not use this for short inline answers — use it only when the user wants a standalone document they can review, edit, and download.
    To attach the report to an outbound message, call `save_as_file(ref="<art_id>", format="docx")` (or `format="pdf"`) and pass the returned `{file_id, name}` into the message's attachments array.
    To revise an existing report, read it with `read_artifact`, then call `update_artifact` with its `artifact_id` and
    the returned `content_hash` as `expected_content_hash`. Prefer a focused exact-text `patch` of the requested
    passage, chart fence and accompanying table; preserve unrelated report content and the report ID.
    """
    body = content.get("content") or ""
    title = content.get("title") or "Untitled report"
    preview = render_markdown_to_text(body) if isinstance(body, str) else ""
    return {
        "title": title,
        "subtitle": shorten(preview, width=80, placeholder="…") if preview else None,
        "content_preview": shorten(preview, width=200, placeholder="…"),
    }
