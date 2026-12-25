"""A report resolves each source once per save while preserving each chart's own presentation."""

from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, call

import pytest

from agentflow_core.artifacts import report_charts
from agentflow_core.artifacts.report_markdown import chart_fences
from agentflow_core.dataset_store import ResolvedDataset
from agentflow_core.datasets import Dataset, DatasetColumn


@pytest.mark.parametrize("chart_count", [1, 12])
async def test_shared_report_sources_are_resolved_once_per_save(monkeypatch, chart_count: int) -> None:
    cache_id = "cr_0123456789ab"
    source = ResolvedDataset(
        cache_id=cache_id,
        tool_name="sales",
        tool_call_id="call-sales",
        created_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
        dataset=Dataset(
            rows=[{"region": "North", "revenue": 12}],
            columns=[
                DatasetColumn(name="region", type_family="string"),
                DatasetColumn(name="revenue", type_family="numeric"),
            ],
        ),
        truncated=False,
        partial_periods=None,
        note=None,
        forecast_levels=None,
    )
    resolve = AsyncMock(return_value=source)
    monkeypatch.setattr(report_charts, "resolve_dataset", resolve)
    charts = [
        {
            "type": "bar",
            "title": f"Chart {index}",
            "ref": cache_id,
            "label_key": "region",
            "series": [{"key": "revenue", "label": f"Revenue {index}"}],
        }
        for index in range(chart_count)
    ]
    markdown = "\n".join("```chart\n" + json.dumps(chart) + "\n```\n" for chart in charts)

    for save in range(2):
        prepared = await report_charts.prepare_report_charts("conversation", markdown)

        assert resolve.await_args_list == [call("conversation", cache_id)] * (save + 1)
        saved = [json.loads(token.content) for token in chart_fences(prepared)]
        assert saved == [
            {
                **{key: value for key, value in chart.items() if key != "ref"},
                "rows": source.dataset.rows,
                "source": {"cache_id": cache_id, "tool_name": "sales", "cached_at": source.created_at.isoformat()},
            }
            for chart in charts
        ]


def _document(charts: list[dict]) -> str:
    return "\n".join("```chart\n" + json.dumps(chart) + "\n```\n" for chart in charts)


_REGION_ROWS = [{"region": "North", "revenue": 3}, {"region": "South", "revenue": 2}]
_REGION_CHART = {"label_key": "region", "series": [{"key": "revenue", "label": "Revenue"}]}
_NEEDS_TYPE = 'needs "type": one of line, bar, donut, scatter, bubble, heatmap'


@pytest.mark.parametrize(
    ("chart", "message"),
    [
        (
            {"type": "area", **_REGION_CHART, "rows": _REGION_ROWS},
            "type 'area' is not a chart type: use \"line\", which draws a shaded area",
        ),
        ({"type": "pie", **_REGION_CHART, "rows": _REGION_ROWS}, "type 'pie' is not a chart type: use \"donut\""),
        (
            {"type": "radar", **_REGION_CHART, "rows": _REGION_ROWS},
            "type 'radar' is not a chart type: radar isn't supported; use a grouped \"bar\"",
        ),
        ({"type": ["bar"], **_REGION_CHART, "rows": _REGION_ROWS}, _NEEDS_TYPE),
        ({"type": {"kind": "bar"}, **_REGION_CHART, "ref": "cr_0123456789ab"}, _NEEDS_TYPE),
        (
            {"type": ["bar"], "series": [{"name": "Revenue", "data": [3, 2]}], "categories": ["North", "South"]},
            "legacy ['bar'] charts have no shared equivalent",
        ),
    ],
    ids=["area", "pie", "radar", "list_type_rows", "object_type_ref", "list_type_legacy"],
)
async def test_unusable_chart_types_in_a_saved_report_name_what_to_write(
    monkeypatch, chart: dict, message: str
) -> None:
    """The text a report save returns to its author; a chat turn hands the same text to the model."""
    monkeypatch.setattr(
        report_charts, "resolve_dataset", AsyncMock(side_effect=AssertionError("a bad type never reads its source"))
    )
    with pytest.raises(report_charts.ReportChartError) as raised:
        prepared = await report_charts.prepare_report_charts("conversation", _document([chart]))
        report_charts.validate_report_charts(prepared, saved_markdown=None)
    assert str(raised.value).startswith("Chart 1:") and message in str(raised.value)


def _legacy_comparison(dash_array: object = None) -> dict:
    options: dict[str, object] = {
        "annotations": {"xaxis": [{"x": "Feb", "label": {"text": "Planned", "orientation": "horizontal"}}]}
    }
    if dash_array is not None:
        options["stroke"] = {"dashArray": dash_array}
    return {
        "type": "line",
        "series": [{"name": "Observed", "data": [2, 3]}, {"name": "Hypothesis", "data": [2, 4]}],
        "categories": ["Jan", "Feb"],
        "options": options,
    }


@pytest.mark.parametrize("dash_array", [[0], [0, True], [0, -1], [0, float("nan")], [0, float("inf")]])
def test_legacy_comparison_rejects_malformed_dash_lengths(dash_array: list[object]) -> None:
    with pytest.raises(report_charts.ReportChartError, match="dashArray"):
        report_charts.adapt_legacy_chart(_legacy_comparison(dash_array))


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"stroke": {"curve": "smooth"}}, "options.stroke.curve"),
        ({"annotations": {"points": [{"x": "Feb"}]}}, "options.annotations.points"),
    ],
)
def test_legacy_conversion_rejects_unrepresented_options(options: dict, message: str) -> None:
    chart = _legacy_comparison([0, 5])
    chart["options"] = options

    with pytest.raises(report_charts.ReportChartError, match=message):
        report_charts.adapt_legacy_chart(chart)


@pytest.mark.parametrize("title", [True, 17, {}, []])
def test_legacy_conversion_rejects_non_string_titles(title: object) -> None:
    chart = _legacy_comparison([0, 5])
    chart["title"] = title

    with pytest.raises(report_charts.ReportChartError, match="title must be a string"):
        report_charts.adapt_legacy_chart(chart)


@pytest.mark.parametrize("dash_length", [-1, True, "5", float("nan"), float("inf")])
def test_shared_line_contract_rejects_malformed_dash_lengths(dash_length: object) -> None:
    spec = {
        "type": "line",
        "rows": [{"period": "Jan", "value": 2}],
        "label_key": "period",
        "series": [{"key": "value", "label": "Value", "dash_length": dash_length}],
    }

    with pytest.raises(report_charts.ReportChartError, match="dash_length"):
        report_charts.validate_report_chart(spec)


async def test_saved_legacy_chart_is_preserved_only_for_matching_saved_occurrences() -> None:
    saved = {**_legacy_comparison([0, 5]), "_rendered_png_file_id": "saved-png"}
    current = [
        {**_legacy_comparison([0, 5]), "_rendered_png_file_id": "current-png"},
        _legacy_comparison([0, 5]),
    ]

    prepared = await report_charts.prepare_report_charts(
        "conversation", _document(current), previous_markdown=_document([saved])
    )

    (preserved, converted) = [json.loads(token.content) for token in chart_fences(prepared)]
    assert preserved == current[0]
    assert converted["rows"] == [
        {"label": "Jan", "Observed": 2, "Hypothesis": 2},
        {"label": "Feb", "Observed": 3, "Hypothesis": 4},
    ]
    assert [series["dash_length"] for series in converted["series"]] == [0, 5]


def test_shared_line_contract_keeps_role_styling_exclusive() -> None:
    spec = {
        "type": "line",
        "rows": [{"period": "Jan", "actual": 2}],
        "label_key": "period",
        "series": [{"key": "actual", "label": "Actual", "role": "actual", "dash_length": 5}],
    }

    with pytest.raises(report_charts.ReportChartError, match="cannot set dash_length"):
        report_charts.validate_report_chart(spec)


@pytest.mark.parametrize("reorder", [False, True])
def test_identical_report_charts_retain_their_own_renderer_stamps(reorder: bool) -> None:
    chart = {
        "type": "bar",
        "label_key": "region",
        "series": [{"key": "revenue", "label": "Revenue"}],
        "rows": [{"region": "North", "revenue": 12}],
    }
    charts = [
        {**chart, "_rendered_png_file_id": "first-png", "_rendered_png_spec_hash": "first-hash"},
        {**chart, "_rendered_png_file_id": "second-png", "_rendered_png_spec_hash": "second-hash"},
    ]
    saved = _document(charts)

    elided = report_charts.elide_chart_rows(saved)
    if reorder:
        elided = _document([json.loads(token.content) for token in reversed(chart_fences(elided))])
        charts.reverse()
    edited = "Revised summary.\n\n" + elided
    restored = report_charts.restore_chart_rows(saved, edited)

    assert [json.loads(token.content) for token in chart_fences(restored)] == charts


def test_legacy_renderer_stamps_restore_one_to_one_only_for_unchanged_occurrences() -> None:
    chart = _legacy_comparison([0, 5])
    first = {**chart, "_rendered_png_file_id": "first-png", "_rendered_png_spec_hash": "first-hash"}
    second = {**chart, "_rendered_png_file_id": "second-png", "_rendered_png_spec_hash": "second-hash"}
    changed = {
        **chart,
        "series": [chart["series"][0], {"name": "Hypothesis", "data": [2, 4.5]}],
        "_rendered_png_file_id": "forged-changed-png",
        "_rendered_png_spec_hash": "forged-changed-hash",
    }
    new = {
        **chart,
        "title": "New comparison",
        "_rendered_png_file_id": "forged-new-png",
        "_rendered_png_spec_hash": "forged-new-hash",
    }
    edited = [
        {**chart, "_rendered_png_file_id": "forged-first-png", "_rendered_png_spec_hash": "forged-first-hash"},
        {**chart, "_rendered_png_file_id": "forged-second-png", "_rendered_png_spec_hash": "forged-second-hash"},
        {**chart, "_rendered_png_file_id": "forged-extra-png", "_rendered_png_spec_hash": "forged-extra-hash"},
        changed,
        new,
    ]

    restored = report_charts.restore_chart_rows(_document([first, second]), _document(edited))
    restored_specs = [json.loads(token.content) for token in chart_fences(restored)]

    assert restored_specs[:2] == [first, second]
    stamp_keys = {"_rendered_png_file_id", "_rendered_png_spec_hash"}
    assert restored_specs[2:] == [
        chart,
        {key: value for key, value in changed.items() if key not in stamp_keys},
        {key: value for key, value in new.items() if key not in stamp_keys},
    ]


@pytest.mark.parametrize("other_source", ["snapshot", "inline"])
@pytest.mark.parametrize("replacement", ["rows", "stub"])
def test_snapshot_rows_cannot_be_substituted_from_another_chart(other_source: str, replacement: str) -> None:
    source = {"cache_id": "cr_0123456789ab", "tool_name": "sales", "cached_at": "2026-10-29T00:00:00Z"}
    chart = {
        "type": "bar",
        "label_key": "region",
        "series": [{"key": "revenue", "label": "Revenue"}],
        "rows": [{"region": "North", "revenue": 12}],
        "source": source,
    }
    other = {**chart, "rows": [{"region": "North", "revenue": 900}]}
    if other_source == "snapshot":
        other["source"] = {**source, "cache_id": "cr_abcdef012345"}
    else:
        del other["source"]
    saved = _document([chart, other])
    (view, other_view) = [json.loads(token.content) for token in chart_fences(report_charts.elide_chart_rows(saved))]

    # The unchanged source can retain its own rows, but cannot claim the other chart's values.
    unchanged = report_charts.restore_chart_rows(saved, _document([{**view, "rows": chart["rows"]}]))
    assert [json.loads(token.content) for token in chart_fences(unchanged)] == [chart]
    with pytest.raises(report_charts.ReportChartError, match="snapshot rows cannot be edited directly"):
        values = other["rows"] if replacement == "rows" else other_view["rows"]
        report_charts.restore_chart_rows(saved, _document([{**view, "rows": values}]))
