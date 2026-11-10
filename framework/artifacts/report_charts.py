"""Report ``chart`` blocks: the shared inline-chart spec written as one JSON object per fenced block.

A block is ``{"type": "line"|"bar"|"donut"|"scatter"|"bubble"|"heatmap", "title"?, ...}`` plus exactly the
attributes the matching chat tag accepts, as JSON values, and one data source: ``rows`` or ``ref``. Reports
are durable documents, so a ``ref`` is resolved when the agent saves the report and replaced by a snapshot
(``rows`` plus ``source`` and the dataset's ``note``). Every block is checked by the chat view validators.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import math
from typing import Any

from markdown_it.token import Token
from pydantic import JsonValue

from framework.artifacts.a2mdx_components import ViewRowLimitExceeded
from framework.artifacts.data_views import validate_rows_spec, validate_view_spec
from framework.artifacts.generation_errors import ArtifactDataRecoveryRequired
from framework.services.dataset_service import (
    DatasetNotDeclaredError,
    DatasetSourceMismatchError,
    DatasetUnavailableError,
    ResolvedDataset,
    resolve_dataset,
)
from framework.services.markdown_render import chart_fences

REPORT_CHART_VIEWS: dict[str, str] = {
    "line": "line_chart",
    "bar": "bar_chart",
    "donut": "donut_chart",
    "scatter": "scatter_chart",
    "bubble": "bubble_chart",
    "heatmap": "heatmap_chart",
}
# Saved-document metadata beside the chart spec: the ref snapshot's provenance, caption and partial periods,
# and the PNG the browser renders for DOCX/PDF exports with the hash of the spec it rendered. The SPA's
# ``BLOCK_FIELDS`` (reportSegments.ts) lists the same keys.
_SOURCE_KEYS = frozenset({"cache_id", "tool_name", "cached_at"})
_SNAPSHOT_KEYS = frozenset({"source", "note", "partial_periods"})
_RENDERER_KEYS = frozenset({"_rendered_png_file_id", "_rendered_png_spec_hash"})
_LEGACY_ROOT_KEYS = frozenset({"type", "title", "series", "categories", "labels", "options"}) | _RENDERER_KEYS
_METADATA_KEYS = _SNAPSHOT_KEYS | _RENDERER_KEYS
# Types the legacy ApexCharts blocks offered that the shared spec draws another way (or not at all).
_RETIRED_TYPES = {
    "area": 'use "line", which draws a shaded area',
    "pie": 'use "donut"',
    "radar": 'radar isn\'t supported; use a grouped "bar" (group_key) instead',
}
_LEGACY_TYPES = {"bar": "bar", "line": "line", "area": "line", "pie": "donut", "donut": "donut"}


class ReportChartError(ValueError):
    """A report chart block the author must correct."""


def _is_shared_spec(spec: dict[str, Any]) -> bool:
    return "rows" in spec or "ref" in spec


def _view_spec(spec: dict[str, Any]) -> tuple[str, str | None, dict[str, JsonValue]]:
    chart_type = spec.get("type")
    if not isinstance(chart_type, str) or chart_type not in REPORT_CHART_VIEWS:
        replacement = _RETIRED_TYPES.get(chart_type) if isinstance(chart_type, str) else None
        raise ReportChartError(
            f"type {chart_type!r} is not a chart type: {replacement}"
            if replacement is not None
            else f'needs "type": one of {", ".join(REPORT_CHART_VIEWS)}'
        )
    title = spec.get("title")
    if title is not None and not isinstance(title, str):
        raise ReportChartError("title must be a string")
    presentation = {
        key: value for key, value in spec.items() if key not in {"type", "title", "rows", "ref", *_METADATA_KEYS}
    }
    return REPORT_CHART_VIEWS[chart_type], title, presentation


def _validate_metadata(spec: dict[str, Any]) -> None:
    source = spec.get("source")
    if source is not None and (
        not isinstance(source, dict)
        or source.keys() != _SOURCE_KEYS
        or not all(isinstance(value, str) for value in source.values())
    ):
        raise ReportChartError("source must be {cache_id, tool_name, cached_at}; it is written when a ref is saved")
    for key in ("note", *sorted(_RENDERER_KEYS)):
        if key in spec and not isinstance(spec[key], str):
            raise ReportChartError(f"{key} must be a string")
    partial = spec.get("partial_periods")
    if partial is not None and (
        not isinstance(partial, dict)
        or partial.keys() != {"column", "values"}
        or not isinstance(partial["column"], str)
        or not isinstance(partial["values"], list)
        or not all(isinstance(value, str) for value in partial["values"])
    ):
        raise ReportChartError("partial_periods must be {column, values}; it is written when a ref is saved")


def validate_report_chart(spec: dict[str, Any]) -> None:
    """Validate a saved block (inline or snapshot ``rows``) with the chat view validators."""
    if "ref" in spec:
        raise ReportChartError(
            "ref is resolved into rows when the agent saves the report; a saved block carries rows, not ref"
        )
    view, title, presentation = _view_spec(spec)
    rows = spec["rows"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ReportChartError("rows must be a JSON array of objects")
    _validate_metadata(spec)
    try:
        validate_rows_spec(view, title, presentation, rows)
    except ValueError as exc:
        raise ReportChartError(str(exc)) from exc


def _saved_block_key(spec: dict[str, Any]) -> str:
    """A block's identity across saves: its spec without the stamps the browser renderer writes back."""
    return json.dumps({key: value for key, value in spec.items() if key not in _RENDERER_KEYS}, sort_keys=True)


def validate_report_charts(markdown: str, *, saved_markdown: str | None) -> None:
    """Check the chart blocks a save adds or changes; legacy ApexCharts blocks stay readable as saved.

    ``saved_markdown`` is the report body this save replaces (``None`` for a new report). A block it
    already holds, unchanged apart from renderer stamps, keeps the contract it was saved under, so
    edits elsewhere in the document and PNG write-backs never re-judge it against newer rules. A new or
    changed block must be one JSON object.
    """
    saved_fences, saved_specs = _object_fences(saved_markdown) if saved_markdown is not None else ([], {})
    saved = frozenset(_saved_block_key(spec) for spec in saved_specs.values())
    saved_bodies = frozenset(token.content for token in saved_fences)
    for number, token in enumerate(chart_fences(markdown), start=1):
        if token.content in saved_bodies:
            continue
        try:
            spec = json.loads(token.content)
        except json.JSONDecodeError as exc:
            raise ReportChartError(f"Chart {number}: must be one JSON object ({exc.msg})") from exc
        if not isinstance(spec, dict):
            raise ReportChartError(f"Chart {number}: must be one JSON object")
        if _is_shared_spec(spec) and _saved_block_key(spec) not in saved:
            try:
                validate_report_chart(spec)
            except ReportChartError as exc:
                raise ReportChartError(f"Chart {number}: {exc}") from exc


def _legacy_object(container: dict[str, Any], key: str) -> dict[str, Any]:
    """An optional nested ApexCharts options object: absent means no settings; any other type is malformed."""
    if key not in container:
        return {}
    value = container[key]
    if not isinstance(value, dict):
        raise ReportChartError(f"legacy chart {key} must be an object; use the shared chart spec")
    return value


def _reject_legacy_keys(container: dict[str, Any], allowed: frozenset[str], path: str) -> None:
    unsupported = sorted(container.keys() - allowed)
    if unsupported:
        location = f"{path}.{unsupported[0]}" if path else unsupported[0]
        raise ReportChartError(f"legacy chart {location} has no shared chart equivalent; use the shared chart spec")


def _legacy_categories(spec: dict[str, Any], options: dict[str, Any]) -> list[Any]:
    xaxis = _legacy_object(options, "xaxis")
    _reject_legacy_keys(xaxis, frozenset({"categories"}), "options.xaxis")
    sources = [
        container[key]
        for container, key in (
            (spec, "categories"),
            (xaxis, "categories"),
            (spec, "labels"),
            (options, "labels"),
        )
        if key in container
    ]
    if not sources or not isinstance(sources[0], list):
        raise ReportChartError("a legacy chart needs series and categories (or labels); use the shared chart spec")
    if any(source != sources[0] for source in sources[1:]):
        raise ReportChartError("legacy chart category fields conflict; use one category source")
    return sources[0]


def _legacy_dash_lengths(options: dict[str, Any], series_count: int, *, line_chart: bool) -> list[int | float] | None:
    stroke = _legacy_object(options, "stroke")
    _reject_legacy_keys(stroke, frozenset({"dashArray"}), "options.stroke")
    if "dashArray" not in stroke:
        return None
    values = stroke["dashArray"]
    if not line_chart:
        raise ReportChartError("legacy stroke.dashArray is supported only on line charts")
    if not isinstance(values, list) or len(values) != series_count:
        raise ReportChartError("legacy stroke.dashArray needs one nonnegative number per series")
    dash_lengths: list[int | float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ReportChartError("legacy stroke.dashArray values must be finite nonnegative numbers")
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite or value < 0:
            raise ReportChartError("legacy stroke.dashArray values must be finite nonnegative numbers")
        dash_lengths.append(value)
    return dash_lengths


def _legacy_event_annotations(options: dict[str, Any], *, category_axis: bool) -> list[dict[str, str]] | None:
    annotations = _legacy_object(options, "annotations")
    _reject_legacy_keys(annotations, frozenset({"xaxis"}), "options.annotations")
    if "xaxis" not in annotations:
        return None
    if not category_axis:
        raise ReportChartError("legacy x-axis annotations need a shared category label axis")
    entries = annotations["xaxis"]
    if not isinstance(entries, list):
        raise ReportChartError("legacy annotations.xaxis must be an array of supported events")
    events: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"x", "label"}:
            raise ReportChartError("legacy x-axis annotations support only x and label.text")
        position = entry["x"]
        label = entry["label"]
        if not isinstance(position, str) or not position.strip():
            raise ReportChartError("legacy x-axis annotation x must be a category label")
        if not isinstance(label, dict) or not {"text"} <= label.keys() <= {"text", "orientation"}:
            raise ReportChartError("legacy x-axis annotations support only x and label.text")
        if not isinstance(label["text"], str) or ("orientation" in label and label["orientation"] != "horizontal"):
            raise ReportChartError("legacy x-axis annotation labels must use horizontal text")
        events.append({"type": "event", "at": position, "label": label["text"]})
    return events


def adapt_legacy_chart(spec: dict[str, Any]) -> dict[str, Any]:
    """Convert a legacy ApexCharts block (type/series/categories) into the shared spec."""
    _reject_legacy_keys(spec, _LEGACY_ROOT_KEYS, "")
    legacy_type = spec.get("type", "bar")
    if not isinstance(legacy_type, str) or legacy_type not in _LEGACY_TYPES:
        raise ReportChartError(
            f"legacy {legacy_type!r} charts have no shared equivalent; write the block in the shared chart spec"
        )
    options = _legacy_object(spec, "options")
    _reject_legacy_keys(
        options, frozenset({"chart", "plotOptions", "xaxis", "labels", "stroke", "annotations"}), "options"
    )
    categories = _legacy_categories(spec, options)
    series = spec.get("series")
    if not isinstance(series, list):
        raise ReportChartError("a legacy chart needs series and categories (or labels); use the shared chart spec")
    title = spec.get("title")
    if title is not None and not isinstance(title, str):
        raise ReportChartError("legacy chart title must be a string")
    adapted: dict[str, Any] = {"type": _LEGACY_TYPES[legacy_type], **({"title": title} if title else {})}
    chart = _legacy_object(options, "chart")
    _reject_legacy_keys(chart, frozenset({"stacked"}), "options.chart")
    if "stacked" in chart and not isinstance(chart["stacked"], bool):
        raise ReportChartError("legacy options.chart.stacked must be boolean")
    if chart.get("stacked") is True and adapted["type"] != "bar":
        raise ReportChartError("legacy stacked charts have a shared equivalent only for bars")
    plot_options = _legacy_object(options, "plotOptions")
    _reject_legacy_keys(plot_options, frozenset({"bar"}), "options.plotOptions")
    bar = _legacy_object(plot_options, "bar")
    _reject_legacy_keys(bar, frozenset({"horizontal"}), "options.plotOptions.bar")
    if "horizontal" in bar and not isinstance(bar["horizontal"], bool):
        raise ReportChartError("legacy options.plotOptions.bar.horizontal must be boolean")
    if adapted["type"] != "bar" and bar.get("horizontal") is True:
        raise ReportChartError("legacy horizontal bars have no shared equivalent for this chart type")
    if adapted["type"] == "donut":
        _legacy_dash_lengths(options, len(series), line_chart=False)
        _legacy_event_annotations(options, category_axis=False)
        if len(series) != len(categories):
            raise ReportChartError("a legacy pie or donut chart needs one value per label")
        adapted["rows"] = [{"label": label, "value": value} for label, value in zip(categories, series, strict=True)]
        adapted.update({"label_key": "label", "series": [{"key": "value", "label": title or "Value"}]})
        return adapted
    names: list[str] = []
    for item in series:
        if (
            not isinstance(item, dict)
            or item.keys() != {"name", "data"}
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("data"), list)
        ):
            raise ReportChartError('each legacy series needs "name" and "data"; use the shared chart spec')
        if len(item["data"]) != len(categories) or item["name"] in names or item["name"] == "label":
            raise ReportChartError("legacy series need unique names and one value per category")
        names.append(item["name"])
    adapted["rows"] = [
        {"label": label, **{item["name"]: item["data"][index] for item in series}}
        for index, label in enumerate(categories)
    ]
    dash_lengths = _legacy_dash_lengths(options, len(names), line_chart=adapted["type"] == "line")
    annotations = _legacy_event_annotations(
        options,
        category_axis=adapted["type"] in {"line", "bar"} and bar.get("horizontal") is not True,
    )
    adapted.update(
        {
            "label_key": "label",
            "series": [
                {
                    "key": name,
                    "label": name,
                    **({"dash_length": dash_lengths[index]} if dash_lengths is not None else {}),
                }
                for index, name in enumerate(names)
            ],
        }
    )
    if annotations is not None:
        adapted["annotations"] = annotations
    if adapted["type"] == "bar" and chart.get("stacked") is True:
        adapted["stacked"] = True
    if adapted["type"] == "bar" and bar.get("horizontal") is True:
        adapted["horizontal"] = True
    return adapted


async def _snapshot(conversation_id: str, spec: dict[str, Any], datasets: dict[str, ResolvedDataset]) -> dict[str, Any]:
    if "rows" in spec:
        raise ReportChartError("use exactly one data source: rows or ref")
    cache_id = spec["ref"]
    if not isinstance(cache_id, str):
        raise ReportChartError('ref must be a "cr_…" cache_id string')
    view, title, presentation = _view_spec(spec)
    resolved = datasets.get(cache_id)
    if resolved is None:
        try:
            resolved = await resolve_dataset(conversation_id, cache_id)
        except DatasetNotDeclaredError as exc:
            raise ReportChartError(
                f"{exc}. Author small inline rows instead, or describe the result in prose."
            ) from exc
        except DatasetSourceMismatchError as exc:
            raise ArtifactDataRecoveryRequired(str(exc)) from exc
        except DatasetUnavailableError as exc:
            raise ArtifactDataRecoveryRequired(str(exc)) from exc
        if resolved is None:
            raise ReportChartError(
                f"{cache_id} is not a cached result issued in this conversation. "
                "Run the source tool and use its cache_id."
            )
        datasets[cache_id] = resolved
    rows = resolved.dataset.rows
    try:
        validate_view_spec(
            view,
            title,
            presentation,
            rows,
            resolved.dataset.columns,
            bound_by_ref=False,
            forecast_levels=resolved.forecast_levels,
        )
    except ViewRowLimitExceeded as exc:
        raise ArtifactDataRecoveryRequired(
            f"{exc} Reports have no density mode: aggregate long series in the tool (a coarser grain) first."
        ) from exc
    except ValueError as exc:
        raise ReportChartError(str(exc)) from exc
    # A rebind replaces the previous snapshot's metadata and any PNG rendered from it.
    snapshot = {key: value for key, value in spec.items() if key != "ref" and key not in _METADATA_KEYS}
    snapshot["rows"] = rows
    snapshot["source"] = {
        "cache_id": resolved.cache_id,
        "tool_name": resolved.tool_name,
        "cached_at": resolved.created_at.isoformat(),
    }
    if resolved.note is not None:
        snapshot["note"] = resolved.note
    if resolved.partial_periods is not None:
        snapshot["partial_periods"] = {
            "column": resolved.partial_periods.column,
            "values": resolved.partial_periods.values,
        }
    return snapshot


def _rewrite_fences(markdown: str, replacements: dict[int, dict[str, Any]], fences: list[Token]) -> str:
    """Replace the chart fences at the given positions (indexes into ``fences``) with new JSON bodies."""
    lines = markdown.splitlines(keepends=True)
    for index in sorted(replacements, reverse=True):
        token = fences[index]
        if token.map is None:
            raise RuntimeError("markdown-it fence tokens always carry their line map")
        start, end = token.map
        body = json.dumps(replacements[index], ensure_ascii=False)
        lines[start:end] = [f"{token.markup}{token.info}\n{body}\n{token.markup}\n"]
    return "".join(lines)


def _object_fences(markdown: str) -> tuple[list[Token], dict[int, dict[str, Any]]]:
    fences = chart_fences(markdown)
    specs: dict[int, dict[str, Any]] = {}
    for index, token in enumerate(fences):
        try:
            spec = json.loads(token.content)
        except json.JSONDecodeError:
            continue
        if isinstance(spec, dict):
            specs[index] = spec
    return fences, specs


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]


def _rows_stub(spec: dict[str, Any], rows: list[Any], *, chart_index: int) -> str:
    """Identify each saved chart occurrence, including identical blocks with their own renderer stamps."""
    digest = _digest(
        {
            "chart_index": chart_index,
            "spec": {key: value for key, value in spec.items() if key not in _RENDERER_KEYS},
            "rows": rows,
        }
    )
    source = spec.get("source")
    origin = f"snapshotted from {source['cache_id']}" if isinstance(source, dict) and "cache_id" in source else "inline"
    return f"<{len(rows)} rows {origin}; not shown #{digest}>"


def elide_chart_rows(markdown: str) -> str:
    """The report as the agent reads and patches it: rows replaced by a stub, renderer stamps left out."""
    fences, specs = _object_fences(markdown)
    elided = {
        index: {
            **{key: value for key, value in spec.items() if key not in _RENDERER_KEYS},
            "rows": _rows_stub(spec, spec["rows"], chart_index=index),
        }
        for index, spec in specs.items()
        if isinstance(spec.get("rows"), list)
    }
    return _rewrite_fences(markdown, elided, fences)


def restore_chart_rows(saved_markdown: str, edited_markdown: str) -> str:
    """Put the saved rows and renderer stamps back behind every stub in an agent's edit of the elided report.

    Snapshot rows are never edited directly: a block keeps its stub, or rebinds ``ref`` (which drops the stub
    and re-snapshots). Inline rows the agent writes as a list are kept as authored. Renderer stamps belong to
    the browser: the saved ones return with their block, and any the agent writes are ignored.
    """
    _saved_fences, saved_specs = _object_fences(saved_markdown)
    saved_by_stub = {
        _rows_stub(spec, spec["rows"], chart_index=index): (
            spec["rows"],
            {key: value for key, value in spec.items() if key in _RENDERER_KEYS},
            {key: value for key, value in spec.items() if key == "source"},
        )
        for index, spec in saved_specs.items()
        if isinstance(spec.get("rows"), list)
    }
    saved_legacy_stamps: dict[str, list[dict[str, Any]]] = {}
    for spec in saved_specs.values():
        if not _is_shared_spec(spec):
            key = _saved_block_key(spec)
            saved_legacy_stamps.setdefault(key, []).append(
                {stamp: spec[stamp] for stamp in _RENDERER_KEYS if stamp in spec}
            )
    legacy_occurrences: Counter[str] = Counter()
    saved_snapshot_rows: dict[str, set[str]] = {}
    for spec in saved_specs.values():
        if "source" in spec and isinstance(spec.get("rows"), list):
            source = json.dumps(spec["source"], sort_keys=True)
            saved_snapshot_rows.setdefault(source, set()).add(_digest(spec["rows"]))
    fences, specs = _object_fences(edited_markdown)
    restored: dict[int, dict[str, Any]] = {}
    for index, edited in specs.items():
        spec = {key: value for key, value in edited.items() if key not in _RENDERER_KEYS}
        if not _is_shared_spec(spec):
            key = _saved_block_key(spec)
            occurrence = legacy_occurrences[key]
            legacy_occurrences[key] += 1
            stamps = saved_legacy_stamps.get(key, [])
            if occurrence < len(stamps):
                spec = {**spec, **stamps[occurrence]}
        if spec != edited:
            restored[index] = spec
        rows = spec.get("rows")
        if isinstance(rows, str):
            if "ref" in spec:
                restored[index] = {key: value for key, value in spec.items() if key != "rows"}
            elif rows in saved_by_stub:
                saved_rows, stamps, saved_source = saved_by_stub[rows]
                if {key: value for key, value in spec.items() if key == "source"} != saved_source:
                    raise ReportChartError(
                        f"Chart {index + 1}: snapshot rows cannot be edited directly; "
                        'rebind its "ref" to change the data.'
                    )
                restored[index] = {**spec, "rows": saved_rows, **stamps}
            else:
                raise ReportChartError(
                    f"Chart {index + 1}: rows {rows!r} is not a saved rows stub. Keep the stub as read, or bind "
                    'new data with "ref" (it replaces the rows).'
                )
        elif (
            isinstance(rows, list)
            and "source" in spec
            and _digest(rows) not in saved_snapshot_rows.get(json.dumps(spec["source"], sort_keys=True), set())
        ):
            raise ReportChartError(
                f'Chart {index + 1}: snapshot rows cannot be edited directly; rebind its "ref" to change the data.'
            )
    return _rewrite_fences(edited_markdown, restored, fences)


async def prepare_report_charts(conversation_id: str, markdown: str, *, previous_markdown: str | None = None) -> str:
    """Rewrite an agent-authored report's chart blocks into saved form.

    ``ref`` blocks become snapshots of the conversation's dataset and legacy ApexCharts blocks are converted
    to the shared spec. An unchanged saved legacy occurrence is kept intact, and inline ``rows`` blocks are
    kept as written for the persistence validator.
    """
    fences = chart_fences(markdown)
    _, previous_specs = _object_fences(previous_markdown) if previous_markdown is not None else ([], {})
    unchanged_legacy = Counter(_saved_block_key(spec) for spec in previous_specs.values() if not _is_shared_spec(spec))
    replacements: dict[int, dict[str, Any]] = {}
    datasets: dict[str, ResolvedDataset] = {}
    for index, token in enumerate(fences):
        number = index + 1
        try:
            spec = json.loads(token.content)
        except json.JSONDecodeError as exc:
            raise ReportChartError(f"Chart {number}: must be one JSON object ({exc.msg})") from exc
        if not isinstance(spec, dict):
            raise ReportChartError(f"Chart {number}: must be one JSON object")
        if "rows" in spec and "ref" not in spec:
            continue
        if not _is_shared_spec(spec):
            key = _saved_block_key(spec)
            if unchanged_legacy[key]:
                unchanged_legacy[key] -= 1
                continue
        try:
            replacements[index] = (
                await _snapshot(conversation_id, spec, datasets) if "ref" in spec else adapt_legacy_chart(spec)
            )
        except ArtifactDataRecoveryRequired as exc:
            raise ArtifactDataRecoveryRequired(f"Chart {number}: {exc}") from exc
        except ReportChartError as exc:
            raise ReportChartError(f"Chart {number}: {exc}") from exc
    return _rewrite_fences(markdown, replacements, fences)


__all__ = [
    "REPORT_CHART_VIEWS",
    "ReportChartError",
    "adapt_legacy_chart",
    "elide_chart_rows",
    "prepare_report_charts",
    "restore_chart_rows",
    "validate_report_chart",
    "validate_report_charts",
]
