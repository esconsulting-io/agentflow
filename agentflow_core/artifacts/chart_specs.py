"""Shared validation for data-bound report and native charts."""

import json
from typing import Any

from agentflow_core.artifacts.a2mdx_components import validate_component_values


def validate_structured_chart_spec(spec: dict[str, Any]) -> None:
    names = {"bar": "BarChart", "scatter": "ScatterChart", "bubble": "BubbleChart", "heatmap": "HeatmapChart"}
    chart_type = spec.get("type", "bar")
    if not isinstance(chart_type, str) or chart_type not in names:
        raise ValueError("Structured report charts require bar, scatter, bubble or heatmap")
    name = names[chart_type]
    attributes = {"rows": "{{/rows}}", "series": json.dumps(spec.get("series"))}
    for key in (
        "label_key",
        "group_key",
        "size_key",
        "x_scale",
        "y_scale",
        "x_label",
        "y_label",
        "value_format",
    ):
        if key not in spec:
            continue
        if not isinstance(spec[key], str):
            raise ValueError(f"Report chart {key} must be a string")
        attributes[key] = spec[key]
    for key in ("stacked", "horizontal", "show_values"):
        if key not in spec:
            continue
        if not isinstance(spec[key], bool):
            raise ValueError(f"Report chart {key} must be a boolean")
        attributes[key] = str(spec[key]).lower()
    validate_component_values(name, attributes, {"rows": spec["rows"]})
