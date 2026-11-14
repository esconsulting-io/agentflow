"""Ref-bound view validation: chat view tags whose only data source is ``ref="cr_…"``.

Ref-bound views reuse the existing chat tag names. The streaming middleware
validates the tag's presentation attributes against the referenced dataset with
the same A2MDX component contracts that inline chart tags, custom artifacts and
report charts use, then passes the tag through unchanged; the client fetches the
rows from the conversation dataset endpoint.
"""

from __future__ import annotations

import html
import json
import re

from pydantic import JsonValue

from framework.artifacts.a2mdx_components import (
    CHART_ROW_LIMIT,
    COMPONENT_ATTRIBUTES,
    WATERFALL_NEEDS_ROWS,
    WATERFALL_TOTAL_IS_COMPUTED,
    validate_component_values,
    validate_table_view,
)
from framework.artifacts.forecast_views import FORECAST_COLUMN, GROUP_COLUMN, forecast_view_issue
from framework.tools.datasets import DatasetColumn, parse_dataset

VIEW_COMPONENTS: dict[str, str] = {
    "line_chart": "LineChart",
    "bar_chart": "BarChart",
    "donut_chart": "DonutChart",
    "scatter_chart": "ScatterChart",
    "heatmap_chart": "HeatmapChart",
    "bubble_chart": "BubbleChart",
    "waterfall_chart": "WaterfallChart",
    "beeswarm_chart": "BeeswarmChart",
    "table": "Table",
    "metric": "Metric",
}
_BOOLEAN_SPEC_KEYS = frozenset({"stacked", "horizontal", "show_values", "sortable", "searchable"})
_JSON_SPEC_KEYS = frozenset({"series", "columns", "bands", "members", "annotations"})
# Data-source and identity attributes never belong in the presentation spec.
_RESERVED_SPEC_KEYS = frozenset({"ref", "rows", "data", "title", "id"})
_CHARTS = frozenset(VIEW_COMPONENTS) - {"table", "metric"}
# Series sharing one value axis must be comparable: when one series' largest magnitude exceeds another's
# by more than this factor, the smaller one renders as a flat line at zero (revenue in dollars beside order
# counts). 50x keeps genuinely related measures together while catching unit mismatches.
_SERIES_MAGNITUDE_RATIO_LIMIT = 50
_SHARED_AXIS_CHARTS = frozenset({"line_chart", "bar_chart", "scatter_chart", "bubble_chart"})
# Charts whose shared renderers draw null series values as gaps; donut, heatmap and metric reject nulls.
_NULL_GAP_CHARTS = frozenset({"line_chart", "bar_chart", "scatter_chart", "bubble_chart"})


def validate_inline_view(view: str, attribute_text: str) -> None:
    """Validate a view tag that carries its own JSON ``rows`` with the same contracts as a ref-bound view.

    The rows are checked against columns read from the rows themselves (no declared type families),
    so encodings, label rules, groups, nulls and row limits match the ref-bound path exactly.
    """
    attributes = _tag_attributes(attribute_text)
    try:
        rows = json.loads(attributes.pop("rows"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"rows must be a complete JSON array: {exc.msg}") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("rows must be a JSON array of objects")
    title, spec = _typed_spec(attributes)
    validate_rows_spec(view, title, spec, rows)


def validate_rows_spec(
    view: str, title: str | None, spec: dict[str, JsonValue], rows: list[dict[str, JsonValue]]
) -> None:
    """Validate a typed view spec over rows it carries itself (inline tags and report chart blocks)."""
    names = list(dict.fromkeys(key for row in rows for key in row))
    validate_view_spec(
        view, title, spec, rows, [DatasetColumn(name=name, type_family=None) for name in names], bound_by_ref=False
    )


def _view_attribute_names(view: str) -> frozenset[str]:
    """Presentation attributes a ref-bound view accepts, besides ``ref`` and ``title``."""
    if view == "donut_chart":
        return frozenset({"label_key", "series", "value_format", "currency"})
    allowed = COMPONENT_ATTRIBUTES[VIEW_COMPONENTS[view]] - {"id", "rows", "title"}
    return allowed - {"value"} if view == "metric" else allowed


_ATTRIBUTE = re.compile(r"""\s+([A-Za-z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _tag_attributes(attribute_text: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    cursor = 0
    for match in _ATTRIBUTE.finditer(attribute_text):
        if attribute_text[cursor : match.start()].strip():
            raise ValueError(f"Malformed view tag attributes near {attribute_text[cursor : match.start()]!r}")
        name = match.group(1)
        if name in attributes:
            raise ValueError(f"Duplicate view tag attribute {name!r}")
        value = match.group(2) if match.group(2) is not None else match.group(3)
        attributes[name] = html.unescape(value)
        cursor = match.end()
    if attribute_text[cursor:].strip():
        raise ValueError(f"Malformed view tag attributes near {attribute_text[cursor:]!r}")
    return attributes


def parse_view_attributes(view: str, attribute_text: str) -> tuple[str | None, dict[str, JsonValue]]:
    """Parse a ref-bound view tag's attributes (``ref`` excluded) into ``(title, spec)``; reject anything malformed.

    JSON-valued attributes (``series``, ``columns``) become arrays and boolean
    attributes become booleans so the spec is typed; every other value stays a string.
    """
    attributes = _tag_attributes(attribute_text)
    if "rows" in attributes or "data" in attributes:
        raise ValueError(
            "Remove rows/data: a tag with ref takes every row from the dataset. Use exactly one data source. "
            f"Valid attributes for <{view}> are ref, title, {', '.join(sorted(_view_attribute_names(view)))}."
        )
    return _typed_spec(attributes)


# Attributes written as a literal number and carried in the typed spec as a JSON number.
_NUMBER_SPEC_KEYS = frozenset({"baseline"})


def _literal_number(name: str, value: str) -> int | float:
    """Read a number-valued tag attribute such as ``baseline="120.5"``."""
    try:
        number = json.loads(value)
    except json.JSONDecodeError:
        number = None
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        raise ValueError(f'{name} must be a literal number, for example {name}="120.5"')
    return number


def _typed_spec(attributes: dict[str, str]) -> tuple[str | None, dict[str, JsonValue]]:
    attributes = dict(attributes)
    title = attributes.pop("title", None)
    spec: dict[str, JsonValue] = {}
    for name, value in attributes.items():
        if name in _JSON_SPEC_KEYS:
            try:
                spec[name] = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{name} must be a complete JSON array: {exc.msg}") from exc
        elif name in _BOOLEAN_SPEC_KEYS:
            if value not in {"true", "false"}:
                raise ValueError(f"{name} must be true or false")
            spec[name] = value == "true"
        elif name in _NUMBER_SPEC_KEYS:
            spec[name] = _literal_number(name, value)
        else:
            spec[name] = value
    return title, spec


def _attribute(key: str, value: JsonValue) -> str:
    if key in _JSON_SPEC_KEYS:
        if not isinstance(value, list):
            raise ValueError(f"{key} must be a JSON array")
        return json.dumps(value)
    if key in _BOOLEAN_SPEC_KEYS:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return "true" if value else "false"
    if key in _NUMBER_SPEC_KEYS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")
        return json.dumps(value)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _field_references(spec: dict[str, JsonValue]) -> list[str]:
    references = [
        spec[key]
        for key in ("label_key", "group_key", "size_key", "field", "row_key", "value_key", "color_key", "detail_key")
        if key in spec
    ]
    for key in ("series", "columns"):
        items = spec.get(key)
        if isinstance(items, list):
            references.extend(item["key"] for item in items if isinstance(item, dict) and "key" in item)
    bands = spec.get("bands")
    if isinstance(bands, list):
        for band in bands:
            if isinstance(band, dict):
                references.extend(band[key] for key in ("lower", "upper") if key in band)
    members = spec.get("members")
    if isinstance(members, list):
        for entry in members:
            if isinstance(entry, dict) and isinstance(entry.get("keys"), list):
                references.extend(entry["keys"])
    return [reference for reference in references if isinstance(reference, str)]


def _validate_comparable_series(view: str, series: list[JsonValue], rows: list[dict[str, JsonValue]]) -> None:
    peaks: dict[str, float] = {}
    for item in series:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        key = item["key"]
        magnitudes = [
            abs(row[key])
            for row in rows
            if isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool)
        ]
        if magnitudes and max(magnitudes) > 0:
            peaks[key] = max(magnitudes)
    if len(peaks) < 2:
        return
    largest = max(peaks, key=peaks.__getitem__)
    smallest = min(peaks, key=peaks.__getitem__)
    if peaks[largest] > _SERIES_MAGNITUDE_RATIO_LIMIT * peaks[smallest]:
        raise ValueError(
            f"<{view}> series {largest!r} (up to {peaks[largest]:g}) and {smallest!r} (up to {peaks[smallest]:g}) "
            f"differ by more than {_SERIES_MAGNITUDE_RATIO_LIMIT}x, so {smallest!r} would be a flat line on the shared "
            "axis. Use one unit or scale per chart: draw them as separate charts."
        )


def validate_view_spec(
    view: str,
    title: str | None,
    spec: dict[str, JsonValue],
    rows: list[dict[str, JsonValue]],
    columns: list[DatasetColumn],
    *,
    bound_by_ref: bool,
    forecast_levels: list[int] | None = None,
) -> None:
    """Validate a view spec against its dataset with the A2MDX component contracts.

    A ref-bound line chart without bands or members has no row ceiling beyond the result-cache size cap, because its
    renderer downsamples long series; every other chart, and any inline rows, keeps ``CHART_ROW_LIMIT``.
    Waterfall and beeswarm charts keep their own ceilings, the same for inline rows and ref-bound datasets.
    """
    dataset = parse_dataset(
        {"rows": rows, "columns": [column.model_dump() for column in columns]}, items_key="rows", columns_key="columns"
    )
    reserved = _RESERVED_SPEC_KEYS & spec.keys()
    if reserved:
        raise ValueError(f"A ref-bound view takes its data only from ref; remove: {', '.join(sorted(reserved))}")
    if view in _CHARTS and "format" in spec:
        raise ValueError(
            'Charts take value_format="number", "percent" or "currency" (with currency="USD" or another ISO 4217 '
            "code), not format; format applies only to table columns and metric."
        )
    if forecast_levels is not None and view == "line_chart":
        by_name = {column.name: column for column in columns}
        forecast_column = by_name.get(FORECAST_COLUMN)
        issue = forecast_view_issue(
            forecast_levels,
            spec,
            grouped=GROUP_COLUMN in by_name,
            currency=forecast_column.currency if forecast_column is not None else None,
        )
        if issue is not None:
            raise ValueError(issue)
    if view == "waterfall_chart" and "total" in spec:
        raise ValueError(WATERFALL_TOTAL_IS_COMPUTED)
    if view == "waterfall_chart" and not rows:
        # Inline rows declare their own columns, so an empty array would otherwise read as unknown fields.
        raise ValueError(WATERFALL_NEEDS_ROWS)
    valid = _view_attribute_names(view)
    unknown = sorted(spec.keys() - valid)
    if unknown:
        raise ValueError(
            f"<{view}> does not support {', '.join(unknown)}. Its valid attributes are ref, title, "
            f"{', '.join(sorted(valid))}."
        )
    attributes = {key: _attribute(key, value) for key, value in spec.items()}
    names = dataset.column_names
    families = {column.name: column.type_family for column in dataset.columns}
    if view in _CHARTS and "label_key" not in spec and "label" not in families:
        raise ValueError(f"<{view}> needs label_key naming the dataset column for its axis or slices; columns: {names}")
    for reference in _field_references(spec):
        if reference not in families:
            raise ValueError(f"Unknown field {reference!r}; dataset columns are {names}")
    series_spec = spec.get("series")
    series_items = series_spec if isinstance(series_spec, list) else []
    numeric_fields = [item["key"] for item in series_items if isinstance(item, dict) and "key" in item]
    numeric_fields.extend(spec[key] for key in ("size_key", "value_key", "color_key") if key in spec)
    if view == "metric" and "field" in spec:
        numeric_fields.append(spec["field"])
    for key in numeric_fields:
        if isinstance(key, str) and families.get(key) not in {"numeric", None}:
            raise ValueError(f"Field {key!r} is {families[key]}, not numeric; plot a numeric column")
    component = VIEW_COMPONENTS[view]
    if view == "table":
        if bound_by_ref:
            validate_table_view(attributes, rows)
        else:
            table_data: dict[str, JsonValue] = {"rows": list(rows)}
            validate_component_values("Table", {**attributes, "rows": "{{/rows}}"}, table_data)
        return
    if view in _CHARTS and title is not None:
        attributes["title"] = title
    if view == "donut_chart":
        label_key = spec.get("label_key")
        only_series = series_items[0] if len(series_items) == 1 else None
        value_key = only_series.get("key") if isinstance(only_series, dict) else None
        if not isinstance(label_key, str) or not isinstance(value_key, str):
            raise ValueError("A ref-bound donut_chart needs label_key and exactly one series")
        slices = [{"label": row.get(label_key), "value": row.get(value_key)} for row in rows]
        donut_attributes = {
            "rows": "{{/rows}}",
            **({"title": title} if title is not None else {}),
            **{key: attributes[key] for key in ("value_format", "currency") if key in attributes},
        }
        validate_component_values(component, donut_attributes, {"rows": slices})
        return
    validate_component_values(
        component,
        {**attributes, "rows": "{{/rows}}"},
        {"rows": rows},
        null_series_gaps=view in _NULL_GAP_CHARTS,
        row_limit=None if bound_by_ref and view == "line_chart" else CHART_ROW_LIMIT,
    )
    # After the component contracts, so every compared series value is already a finite number.
    if view in _SHARED_AXIS_CHARTS:
        _validate_comparable_series(view, series_items, rows)


__all__ = [
    "VIEW_COMPONENTS",
    "parse_view_attributes",
    "validate_inline_view",
    "validate_rows_spec",
    "validate_view_spec",
]
