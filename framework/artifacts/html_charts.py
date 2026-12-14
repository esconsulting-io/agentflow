"""Native chart slots in static HTML; browser captures never replace authoring source."""

import hashlib
import json
import math
from typing import Any

from bs4 import BeautifulSoup

from framework import attachments
from framework.artifacts.chart_specs import validate_structured_chart_spec

# Versioned with browser renderers so corrected drawings replace older captures.
HTML_CHART_RENDERER_VERSION = 5
MAX_CANVAS_CHARTS = 8
MAX_NATIVE_CHART_CATEGORIES = 2000
MAX_NATIVE_CHART_SERIES = 8
MAX_RENDERED_HTML_BYTES = 4 * 1024 * 1024

HTML_CHART_GUIDANCE = (
    """For numeric charts, use native charts rather than drawing axes, labels or marks yourself.
Place an empty figure anywhere in your HTML layout. Its data-chart attribute contains a report chart JSON spec:
<figure data-chart='{"type":"bar","title":"Revenue (USD)","categories":["Q1","Q2"],
"series":[{"name":"Revenue","data":[100000,150000]}]}'></figure>
Use single quotes around the attribute and HTML-escape apostrophes in its JSON (&#39;).
Supported types: line, area and bar with categories/series; grouped scatter, stacked bar, bubble and heatmap
use the existing report rows/series form, e.g.
{"type":"bubble","title":"Reach","rows":[{"x":2,"y":4,"size":8,"group":"A"}],
"series":[{"key":"y","label":"Reach"}],"label_key":"x","group_key":"group","size_key":"size"}.
Rows are ordinary records. label_key names the x/category column.
series lists numeric columns as {"key":"column","label":"Legend"}.
For scatter and bubble only, group_key names a grouping column. For bubble only, size_key names bubble size.
For bar only, stacked=true stacks the series; each row is one x category.
For heatmap, each row is one x category and each series is one y category. Do not use group_key or size_key on heatmaps.
Example heatmap: {"type":"heatmap","rows":[{"month":"Apr","product":0.2,"platform":0.5},
{"month":"May","product":0.4,"platform":0.3}],"label_key":"month",
"series":[{"key":"product","label":"Product"},{"key":"platform","label":"Platform"}],
"value_format":"percent","show_values":true}.
Use value_format="percent" for fraction values (0.6 displays as 60%).
Use an optional chart title for its heading; do not add a second heading to that chart card.
Captions and notes may add distinct context. No Apex options or scripts.
Keep each figure empty; the app renders native charts and includes their images in downloaded HTML.
"""
    + (
        f"At most {MAX_CANVAS_CHARTS} charts, with at most {MAX_NATIVE_CHART_CATEGORIES} categories or rows and "
        f"{MAX_NATIVE_CHART_SERIES} series per chart. Aggregate larger datasets first.\n"
    )
    + """Layout, typography, illustrations and surrounding HTML/CSS remain flexible within the sandbox.
To edit a chart, update its data-chart JSON with the existing artifact edit tools; preserve the artifact ID.
"""
)


def html_chart_source_hash(html: str) -> str:
    return hashlib.sha256(html.encode("utf-8")).hexdigest()


def validate_html_chart_slots(html: str) -> bool:
    """Validate every slot at the same persistence boundary as ordinary HTML safety."""
    slots = BeautifulSoup(html, "html.parser").select("[data-chart]")
    if len(slots) > MAX_CANVAS_CHARTS:
        raise ValueError(f"HTML canvas supports at most {MAX_CANVAS_CHARTS} native charts")
    for slot in slots:
        if slot.name != "figure" or slot.get_text(strip=True) or slot.find(True):
            raise ValueError("data-chart must be on an empty figure")
        try:
            spec = json.loads(str(slot["data-chart"]))
        except (ValueError, TypeError) as exc:
            raise ValueError("data-chart must contain valid chart JSON") from exc
        validate_native_chart_spec(spec)
    return bool(slots)


def validate_native_chart_spec(spec: Any) -> None:
    if not isinstance(spec, dict) or "options" in spec:
        raise ValueError("Native chart spec must be an object without Apex options")
    if "title" in spec and not isinstance(spec["title"], str):
        raise ValueError("Native chart title must be a string")
    if "rows" in spec:
        supported = {
            "type",
            "title",
            "rows",
            "series",
            "label_key",
            "group_key",
            "size_key",
            "x_scale",
            "y_scale",
            "x_label",
            "y_label",
            "value_format",
            "stacked",
            "horizontal",
            "show_values",
        }
        unsupported = set(spec) - supported
        if unsupported:
            raise ValueError(f"Unsupported native structured chart fields: {', '.join(sorted(unsupported))}")
        if not isinstance(spec["rows"], list) or not spec["rows"]:
            raise ValueError("Native chart rows must contain at least one data row")
        validate_structured_chart_spec(spec)
        return
    if not isinstance(spec.get("type"), str) or spec["type"] not in {"line", "area", "bar"}:
        raise ValueError("Native line, area and bar charts require categories and series; XY charts require rows")
    unsupported = set(spec) - {"type", "title", "categories", "series", "stacked"}
    if unsupported:
        raise ValueError(f"Unsupported native category chart fields: {', '.join(sorted(unsupported))}")
    if "stacked" in spec and (spec["type"] != "bar" or not isinstance(spec["stacked"], bool)):
        raise ValueError("Native bar chart stacked must be a boolean")
    categories, series = spec.get("categories"), spec.get("series")
    if not isinstance(categories, list) or not categories or not all(isinstance(c, str) for c in categories):
        raise ValueError("Native chart categories must be a non-empty string array")
    if not isinstance(series, list) or not series:
        raise ValueError("Native chart series must be a non-empty array")
    if len(categories) > MAX_NATIVE_CHART_CATEGORIES:
        raise ValueError(f"Native charts support at most {MAX_NATIVE_CHART_CATEGORIES} categories")
    if len(series) > MAX_NATIVE_CHART_SERIES:
        raise ValueError(f"Native charts support at most {MAX_NATIVE_CHART_SERIES} series")
    for item in series:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("Native chart series require a name and data array")
        data = item.get("data")
        if not isinstance(data, list) or len(data) != len(categories):
            raise ValueError("Native chart data must match the number of categories")
        try:
            valid = all(v is None or (type(v) in {int, float} and math.isfinite(v)) for v in data)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("Native chart values must be finite numbers or null")


async def html_canvas_export_source(html: str, state: dict[str, Any], *, conversation_id: str, tenant: str) -> str:
    """Require a capture of this exact source, never export empty slots or an older chart."""
    if not validate_html_chart_slots(html):
        return html
    capture = state.get("html_chart_export")
    if (
        not isinstance(capture, dict)
        or capture.get("source_hash") != html_chart_source_hash(html)
        or capture.get("renderer_version") != HTML_CHART_RENDERER_VERSION
    ):
        raise ValueError(
            "Open this HTML canvas in the app and wait for its charts to finish rendering before exporting."
        )
    from framework.artifacts.html_safety import (  # noqa: PLC0415  # LAYER-1: cycle via framework.artifacts.html_safety
        validate_html_canvas_document,
    )

    file_id = capture.get("file_id")
    if not isinstance(file_id, str):
        raise ValueError("HTML canvas export is missing its rendered file.")
    metadata = await attachments.get_attachment_metadata(file_id, tenant=tenant)
    if not metadata or metadata.get("conversation_id") != conversation_id or metadata.get("file_type") != ".html":
        raise ValueError("HTML canvas export file is unavailable in this conversation.")
    rendered = (await attachments.fetch_attachment_bytes(file_id, tenant=tenant)).decode("utf-8")
    validate_html_canvas_document(rendered, max_bytes=MAX_RENDERED_HTML_BYTES)
    if validate_html_chart_slots(rendered):
        raise ValueError("HTML canvas export still contains unrendered chart slots.")
    return rendered
