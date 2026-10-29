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
