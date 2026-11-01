"""A report resolves each source once per save while preserving each chart's own presentation."""

from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, call

import pytest

from framework.artifacts import report_charts
from framework.services.dataset_service import ResolvedDataset
from framework.services.markdown_render import chart_fences
from framework.tools.datasets import Dataset, DatasetColumn


@pytest.mark.asyncio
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
