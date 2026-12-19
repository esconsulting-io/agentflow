"""Chart tags as a model writes them, shared by the stream rule tests and the full chat-turn tests.

``waterfall_chart()`` and ``beeswarm_chart()`` default to the largest chart the rules accept, so one changed
argument is one broken rule.
"""

from __future__ import annotations

import html
import json
from typing import Any


def rows_attribute(rows: list[dict[str, Any]]) -> str:
    # Compact JSON: the scripted model streams one delta per whitespace-separated word.
    return "rows='" + json.dumps(rows, separators=(",", ":")) + "'"


def view_tag(view: str, rows: list[dict[str, Any]], attributes: dict[str, str | None]) -> str:
    body = " ".join(f'{name}="{value}"' for name, value in attributes.items() if value is not None)
    return f"<{view} {rows_attribute(rows)} {body} />"


def annotations_attribute(entries: list[dict[str, Any]]) -> str:
    return "annotations='" + json.dumps(entries, separators=(",", ":")).replace("'", "&apos;") + "'"


WATERFALL_STEPS = [
    {"step": f"Step {index}", "change": index - 15, "detail": None if index else "d" * 40} for index in range(30)
]


_WATERFALL_ATTRIBUTES: dict[str, str | None] = {
    "label_key": "step",
    "value_key": "change",
    "detail_key": "detail",
    "baseline": "1200",
    "baseline_label": "b" * 40,
    "total_label": "t" * 40,
    "baseline_note": "n" * 40,
    "total_note": "m" * 40,
}


def waterfall_chart(rows: list[dict[str, Any]] | None = None, **attributes: str | None) -> str:
    return view_tag(
        'chart kind="waterfall"', WATERFALL_STEPS if rows is None else rows, {**_WATERFALL_ATTRIBUTES, **attributes}
    )


def waterfall_rows(**first_row: Any) -> list[dict[str, Any]]:
    return [{**WATERFALL_STEPS[0], **first_row}, *WATERFALL_STEPS[1:3]]


BEESWARM_POINTS = [
    {"team": f"Team {index % 20}", "days": index - 10.5, "share": index % 2 if index else None, "note": "n" * 80}
    for index in range(40)
]


_BEESWARM_ATTRIBUTES: dict[str, str | None] = {
    "label_key": "team",
    "value_key": "days",
    "color_key": "share",
    "color_low_label": "l" * 20,
    "color_high_label": "h" * 20,
    "color_label": "c" * 40,
    "detail_key": "note",
    "x_label": "x" * 60,
}


def beeswarm_chart(rows: list[dict[str, Any]] | None = None, **attributes: str | None) -> str:
    return view_tag(
        'chart kind="beeswarm"', BEESWARM_POINTS if rows is None else rows, {**_BEESWARM_ATTRIBUTES, **attributes}
    )


def beeswarm_rows(**first_row: Any) -> list[dict[str, Any]]:
    return [{**BEESWARM_POINTS[0], **first_row}, *BEESWARM_POINTS[1:3]]


MEMBER_ROWS = [
    {"x": "a", "mean": 1, "peak": 2, "g": "north", "m1": 0.5, "m2": 1.5, "m3": 1, "m4": 2},
    {"x": "b", "mean": 2, "peak": 3, "g": "south", "m1": None, "m2": 2.5, "m3": 2, "m4": 3},
]


MEMBER_SERIES = [{"key": "mean", "label": "Mean"}, {"key": "peak", "label": "Peak"}]


def member_chart(
    members: list[Any],
    *,
    view: str = 'chart kind="line"',
    rows: list[dict[str, Any]] = MEMBER_ROWS,
    series: list[dict[str, Any]] = MEMBER_SERIES,
    extra: str = "",
) -> str:
    def attribute(value: Any) -> str:
        return html.escape(json.dumps(value, separators=(",", ":")))

    return (
        f'<{view} rows="{attribute(rows)}" label_key="x"{extra} series="{attribute(series)}" '
        f'members="{attribute(members)}" />'
    )
