"""Names of dataset views referenced by artifact types."""

from __future__ import annotations

from collections.abc import Mapping

CHART_KIND_VIEWS: dict[str, str] = {
    "line": "line_chart",
    "bar": "bar_chart",
    "donut": "donut_chart",
    "scatter": "scatter_chart",
    "bubble": "bubble_chart",
    "heatmap": "heatmap_chart",
    "waterfall": "waterfall_chart",
    "beeswarm": "beeswarm_chart",
}


def dataset_view_name(artifact_type: str, content: Mapping[str, object]) -> str | None:
    """The data view a dataset-bound artifact draws (``table``, ``metric`` or a dataset ``chart`` kind), else None."""
    if artifact_type in {"table", "metric"}:
        return artifact_type
    kind = content.get("kind")
    return CHART_KIND_VIEWS.get(kind) if artifact_type == "chart" and isinstance(kind, str) else None
