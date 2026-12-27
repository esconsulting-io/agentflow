"""Every chart rule, proved on the real response stream: the tag is withdrawn and its feedback names the rule.

``ArtifactMiddleware`` parses, validates and rejects a tag exactly as a chat turn does; ``generation_feedback`` is
the text the turn loop hands the model. That the model then receives it and the repaired chart is saved needs a
whole turn, and ``tests/integration/test_data_bound_views.py`` proves it there.
"""

from __future__ import annotations

import html
import json
from typing import Any

import pytest

from agentflow_core.streaming.artifact_middleware import ArtifactMiddleware
from tests.fixtures.data_views.chart_tags import (
    BEESWARM_POINTS,
    MEMBER_SERIES,
    WATERFALL_STEPS,
    annotations_attribute,
    beeswarm_chart,
    beeswarm_rows,
    member_chart,
    rows_attribute,
    view_tag,
    waterfall_chart,
    waterfall_rows,
)
from tests.fixtures.data_views.sales import sales_timeseries

SERIES_REVENUE = 'series=\'[{"key":"revenue","label":"Revenue"}]\''


async def stream(tag: str) -> tuple[ArtifactMiddleware, str]:
    middleware = ArtifactMiddleware(
        conversation_id="conv_chart_rules", message_id="part_chart_rules", allowed_artifact_types=frozenset({"chart"})
    )
    output = await middleware.process_chunk(tag)
    return middleware, output + await middleware.flush()


async def assert_fed_back(persisted: list[Any], tag: str, expected: str) -> None:
    middleware, output = await stream(tag)
    assert output == "" and persisted == []
    assert middleware.generation_feedback is not None
    assert middleware.generation_feedback.startswith("A <chart> you wrote failed server validation")
    assert expected in middleware.generation_feedback
    assert middleware.rejected_output == tag


WATERFALL_RULES = [
    (waterfall_chart([]), "WaterfallChart.rows must contain between 1 and 30 rows"),
    (
        waterfall_chart([*WATERFALL_STEPS, {"step": "Step 30", "change": 1, "detail": None}]),
        "WaterfallChart.rows cannot contain more than 30 rows",
    ),
    (waterfall_chart(waterfall_rows(step="Step 2")), "WaterfallChart repeats step value 'Step 2'"),
    (waterfall_chart(waterfall_rows(step="")), "WaterfallChart row label must be a nonempty string"),
    (waterfall_chart(waterfall_rows(step=7)), "WaterfallChart row label must be a nonempty string"),
    (waterfall_chart(waterfall_rows(change="3")), "WaterfallChart step change must be a finite number"),
    (waterfall_chart(waterfall_rows(change=None)), "WaterfallChart step change must be a finite number"),
    (
        waterfall_chart(waterfall_rows(detail="d" * 41)),
        "WaterfallChart row detail must be a string of at most 40 characters or null",
    ),
    (
        waterfall_chart(waterfall_rows(detail=12)),
        "WaterfallChart row detail must be a string of at most 40 characters or null",
    ),
    (waterfall_chart(baseline=None), "WaterfallChart requires attributes: baseline"),
    (waterfall_chart(baseline="about 1200"), 'baseline must be a literal number, for example baseline="120.5"'),
    (waterfall_chart(baseline="true"), 'baseline must be a literal number, for example baseline="120.5"'),
    (waterfall_chart(baseline="1e999"), "WaterfallChart.baseline must be a finite number"),
    (
        waterfall_chart(waterfall_rows(change=1e308), baseline="1e308"),
        "WaterfallChart baseline plus its steps must remain a finite number",
    ),
    (waterfall_chart(baseline_label=None), "WaterfallChart requires attributes: baseline_label"),
    (waterfall_chart(total_label=None), "WaterfallChart requires attributes: total_label"),
    (waterfall_chart(value_key=None), "WaterfallChart requires attributes: value_key"),
    (waterfall_chart(label_key=None), '<chart kind="waterfall"> needs label_key naming the dataset column'),
    (waterfall_chart(baseline_label=""), "WaterfallChart.baseline_label must be 1 to 40 characters"),
    (waterfall_chart(baseline_label="b" * 41), "WaterfallChart.baseline_label must be 1 to 40 characters"),
    (waterfall_chart(total_label=""), "WaterfallChart.total_label must be 1 to 40 characters"),
    (waterfall_chart(total_label="t" * 41), "WaterfallChart.total_label must be 1 to 40 characters"),
    (waterfall_chart(baseline_note="n" * 41), "WaterfallChart.baseline_note must be at most 40 characters"),
    (waterfall_chart(total_note="m" * 41), "WaterfallChart.total_note must be at most 40 characters"),
    (
        waterfall_chart(value_key="step"),
        "WaterfallChart label_key, value_key, detail_key must name different columns",
    ),
    (
        waterfall_chart(detail_key="change"),
        "WaterfallChart label_key, value_key, detail_key must name different columns",
    ),
    (waterfall_chart(value_key="amount"), "Unknown field 'amount'"),
    (
        waterfall_chart(total="1355"),
        "WaterfallChart has no total attribute: the final value is always baseline plus",
    ),
    (waterfall_chart(value_format="currency"), 'WaterfallChart value_format="currency" requires currency'),
    (waterfall_chart(value_format="compact"), "WaterfallChart.value_format must be number, percent, or currency"),
    *[
        (waterfall_chart(**{attribute: "[]"}), f'<chart kind="waterfall"> does not support {attribute}')
        for attribute in ("series", "group_key", "bands", "members", "annotations")
    ],
]


@pytest.mark.parametrize(("tag", "expected"), WATERFALL_RULES, ids=[expected for _tag, expected in WATERFALL_RULES])
async def test_every_waterfall_rule_is_fed_back(persisted, tag, expected):
    await assert_fed_back(persisted, tag, expected)


_UNCOLORED = {"color_key": None, "color_low_label": None, "color_high_label": None, "color_label": None}


BEESWARM_RULES = [
    (
        beeswarm_chart([*BEESWARM_POINTS, {"team": "Team 20", "days": 1, "share": 0.5, "note": None}]),
        "BeeswarmChart cannot contain more than 20 distinct team values",
    ),
    (beeswarm_chart(beeswarm_rows(team="")), "BeeswarmChart row label must be a nonempty string"),
    (beeswarm_chart(beeswarm_rows(days=None)), "BeeswarmChart point days must be a finite number"),
    (beeswarm_chart(beeswarm_rows(days="4")), "BeeswarmChart point days must be a finite number"),
    (beeswarm_chart(beeswarm_rows(share=1.5)), "BeeswarmChart share values must be numbers from 0 to 1, or null"),
    (beeswarm_chart(beeswarm_rows(share=-0.1)), "BeeswarmChart share values must be numbers from 0 to 1, or null"),
    (beeswarm_chart(beeswarm_rows(share="0.5")), "BeeswarmChart share values must be numbers from 0 to 1, or null"),
    (
        beeswarm_chart(beeswarm_rows(note="n" * 81)),
        "BeeswarmChart row note must be a string of at most 80 characters or null",
    ),
    (beeswarm_chart(value_key=None), "BeeswarmChart requires attributes: value_key"),
    (beeswarm_chart(label_key=None), '<chart kind="beeswarm"> needs label_key naming the dataset column'),
    (
        beeswarm_chart(color_low_label=None),
        "BeeswarmChart.color_key requires color_low_label, the names of the two ends of the color scale",
    ),
    (
        beeswarm_chart(color_high_label=None),
        "BeeswarmChart.color_key requires color_high_label, the names of the two ends of the color scale",
    ),
    (
        beeswarm_chart(**{**_UNCOLORED, "color_low_label": "Low", "color_high_label": "High"}),
        "BeeswarmChart color_high_label, color_low_label require color_key",
    ),
    (beeswarm_chart(**{**_UNCOLORED, "color_label": "Share"}), "BeeswarmChart color_label require color_key"),
    (beeswarm_chart(color_low_label=""), "BeeswarmChart.color_low_label must be 1 to 20 characters"),
    (beeswarm_chart(color_low_label="l" * 21), "BeeswarmChart.color_low_label must be 1 to 20 characters"),
    (beeswarm_chart(color_high_label="h" * 21), "BeeswarmChart.color_high_label must be 1 to 20 characters"),
    (beeswarm_chart(color_label="c" * 41), "BeeswarmChart.color_label must be at most 40 characters"),
    (beeswarm_chart(x_label="x" * 61), "BeeswarmChart.x_label must be at most 60 characters"),
    (
        beeswarm_chart(color_key="days"),
        "BeeswarmChart label_key, value_key, color_key, detail_key must name different columns",
    ),
    (
        beeswarm_chart(detail_key="team"),
        "BeeswarmChart label_key, value_key, color_key, detail_key must name different columns",
    ),
    (beeswarm_chart(color_key="tint"), "Unknown field 'tint'"),
    (beeswarm_chart(value_format="currency", currency="US"), "'US' is not an ISO 4217 currency code"),
    *[
        (beeswarm_chart(**{attribute: "[]"}), f'<chart kind="beeswarm"> does not support {attribute}')
        for attribute in ("series", "group_key", "bands", "members", "annotations")
    ],
]


@pytest.mark.parametrize(("tag", "expected"), BEESWARM_RULES, ids=[expected for _tag, expected in BEESWARM_RULES])
async def test_every_beeswarm_rule_is_fed_back(persisted, tag, expected):
    await assert_fed_back(persisted, tag, expected)


@pytest.mark.parametrize(
    ("tag", "rows"),
    [(waterfall_chart(), WATERFALL_STEPS), (beeswarm_chart(), BEESWARM_POINTS)],
    ids=["waterfall", "beeswarm"],
)
async def test_the_largest_chart_the_rules_accept_is_saved(persisted, tag, rows):
    """30 steps or 20 lanes with every label, note and detail at its limit: one more of any is a rule above."""
    middleware, _output = await stream(tag)
    assert middleware.generation_feedback is None
    (saved,) = persisted
    assert saved.content["dataset"]["rows"] == rows


async def test_inline_beeswarm_accepts_6000_points_and_rejects_one_more(persisted):
    points = [{"g": "a", "v": index} for index in range(6001)]
    attributes = {"label_key": "g", "value_key": "v"}
    await assert_fed_back(
        persisted,
        view_tag('chart kind="beeswarm"', points, attributes),
        "BeeswarmChart.rows cannot contain more than 6000 rows",
    )
    middleware, _output = await stream(view_tag('chart kind="beeswarm"', points[:6000], attributes))
    assert middleware.generation_feedback is None
    (saved,) = persisted
    assert saved.content["dataset"]["rows"] == points[:6000]


async def test_inline_rows_over_the_chart_limit_are_fed_back(persisted):
    rows = [{"label": f"p{index}", "value": index} for index in range(2001)]
    series = 'series=\'[{"key":"value","label":"Value"}]\''
    await assert_fed_back(
        persisted, f"<chart kind='line' {rows_attribute(rows)} {series} />", "cannot contain more than 2000 rows"
    )
    middleware, _output = await stream(f"<chart kind='line' {rows_attribute(rows[:2000])} {series} />")
    assert middleware.generation_feedback is None
    (saved,) = persisted
    assert saved.content["dataset"]["rows"] == rows[:2000]


async def test_inline_rows_with_an_integer_beyond_float_range_are_fed_back(persisted):
    rows = [{"month": "Jan", "revenue": 10**400, "orders": 1}, {"month": "Feb", "revenue": 2, "orders": 3}]
    both = 'series=\'[{"key":"revenue","label":"Revenue"},{"key":"orders","label":"Orders"}]\''
    await assert_fed_back(
        persisted,
        f"<chart kind='line' {rows_attribute(rows)} label_key=\"month\" {both} />",
        "LineChart series revenue must be a finite number",
    )


_FORECAST_SERIES = [
    {"key": "a", "label": "Actual", "role": "actual"},
    {"key": "f", "label": "Forecast", "role": "forecast"},
]


@pytest.mark.parametrize(
    ("rows", "bands", "expected"),
    [
        (
            [{"d": "a", "a": 10, "f": 10, "lo": 10, "hi": 10}, {"d": "b", "a": None, "f": 12, "lo": 13, "hi": 15}],
            [{"for": "f", "lower": "lo", "upper": "hi", "label": "80% interval"}],
            "needs lo <= f <= hi",
        ),
        (
            [
                {"d": "a", "a": 10, "f": 10, "l8": 10, "h8": 10, "l9": 10, "h9": 10},
                {"d": "b", "a": None, "f": 12, "l8": 9, "h8": 15, "l9": 11, "h9": 13},
            ],
            [
                {"for": "f", "lower": "l8", "upper": "h8", "label": "80% interval"},
                {"for": "f", "lower": "l9", "upper": "h9", "label": "95% interval"},
            ],
            "the 95% band must contain the narrower band",
        ),
        (
            [{"d": "a", "a": 10, "f": 10, "lo": 10, "hi": 10}, {"d": "b", "a": None, "f": 12, "lo": 11, "hi": 13}],
            [{"for": "f", "lower": "lo", "upper": "hi", "label": "likely range"}],
            "must state its interval level",
        ),
        (
            [{"d": "a", "a": 10, "f": None, "lo": 9, "hi": 11}, {"d": "b", "a": 11, "f": 11, "lo": 11, "hi": 11}],
            [{"for": "f", "lower": "lo", "upper": "hi", "label": "80% interval"}],
            "must be null where f is null",
        ),
    ],
    ids=["order", "nesting", "missing_level", "misaligned_nulls"],
)
async def test_band_rules_are_fed_back(persisted, rows, bands, expected):
    tag = (
        f"<chart kind='line' {rows_attribute(rows)} label_key=\"d\" "
        f"series='{json.dumps(_FORECAST_SERIES)}' bands='{json.dumps(bands)}' />"
    )
    await assert_fed_back(persisted, tag, expected)


@pytest.mark.parametrize(
    ("series", "grouping", "expected"),
    [
        (
            [{"key": "a", "label": "Actual", "role": ["actual"]}, _FORECAST_SERIES[1]],
            "",
            'LineChart series role must be "actual" or "forecast"',
        ),
        (_FORECAST_SERIES, 'group_key="g"', "LineChart group value must be a nonempty string"),
    ],
    ids=["list_role", "list_group"],
)
async def test_unhashable_series_roles_and_band_groups_are_fed_back(persisted, series, grouping, expected):
    rows = [
        {"d": "a", "g": ["x"], "a": 10, "f": 10, "lo": 10, "hi": 10},
        {"d": "b", "g": ["x"], "a": None, "f": 12, "lo": 11, "hi": 13},
    ]
    bands = [{"for": "f", "lower": "lo", "upper": "hi", "label": "80% interval"}]
    tag = (
        f"<chart kind='line' {rows_attribute(rows)} label_key=\"d\" {grouping} "
        f"series='{json.dumps(series)}' bands='{json.dumps(bands)}' />"
    )
    await assert_fed_back(persisted, tag, expected)


FORECAST_MEMBER_ROWS = [
    {"x": "a", "act": 10, "fc": 10, "lo": 10, "hi": 10, "m1": 9},
    {"x": "b", "act": None, "fc": 12, "lo": 11, "hi": 13, "m1": 12},
]

FORECAST_MEMBER_SERIES = [
    {"key": "act", "label": "Actual", "role": "actual"},
    {"key": "fc", "label": "Forecast", "role": "forecast"},
]

FORECAST_MEMBER_BANDS = html.escape(
    json.dumps([{"for": "fc", "lower": "lo", "upper": "hi", "label": "80% interval"}], separators=(",", ":"))
)


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        (
            member_chart([{"for": "mean", "keys": ["m1", "m2"], "label": "Rows"}], view='chart kind="bar"'),
            '<chart kind="bar"> does not support members',
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m2"], "label": "{{/label}}"}]),
            "LineChart.members must be literal presentation metadata",
        ),
        (member_chart([]), "LineChart.members must contain 1 or 2 entries"),
        (
            member_chart(
                [
                    {"for": "mean", "keys": ["m1", "m2"], "label": "Rows"},
                    {"for": "peak", "keys": ["m3", "m4"], "label": "Peak rows"},
                    {"for": "peak", "keys": ["g", "x"], "label": "More rows"},
                ]
            ),
            "LineChart.members must contain 1 or 2 entries",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m2"], "label": "Rows", "color": "red"}]),
            "LineChart members require exactly for, keys and label",
        ),
        (
            member_chart([{"for": "m3", "keys": ["m1", "m2"], "label": "Rows"}]),
            "LineChart members for 'm3' must name a declared series key",
        ),
        (
            member_chart(
                [
                    {"for": "mean", "keys": ["m1", "m2"], "label": "Rows"},
                    {"for": "mean", "keys": ["m3", "m4"], "label": "More rows"},
                ]
            ),
            "LineChart members name the series 'mean' more than once",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1"], "label": "Rows"}]),
            "LineChart members keys must be an array of 2 to 100 column names",
        ),
        (
            member_chart(
                [{"for": "mean", "keys": [f"m{index}" for index in range(101)], "label": "Rows"}],
                rows=[{"x": "a", "mean": 1, "peak": 2, **{f"m{index}": 1 for index in range(101)}}],
            ),
            "LineChart members keys must be an array of 2 to 100 column names",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m1"], "label": "Rows"}]),
            "LineChart members keys must be distinct",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "peak"], "label": "Rows"}]),
            "another members entry's column: peak",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "x"], "label": "Rows"}]),
            "another members entry's column: x",
        ),
        (
            member_chart(
                [{"for": "fc", "keys": ["m1", "lo"], "label": "Rows"}],
                rows=FORECAST_MEMBER_ROWS,
                series=FORECAST_MEMBER_SERIES,
                extra=f' bands="{FORECAST_MEMBER_BANDS}"',
            ),
            "another members entry's column: lo",
        ),
        (
            member_chart(
                [
                    {"for": "mean", "keys": ["m1", "m2"], "label": "Rows"},
                    {"for": "peak", "keys": ["m2", "m3"], "label": "Peak rows"},
                ]
            ),
            "another members entry's column: m2",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m2"], "label": " "}]),
            "LineChart members label must be a nonempty string of at most 40 characters",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m2"], "label": "r" * 41}]),
            "LineChart members label must be a nonempty string of at most 40 characters",
        ),
        (
            member_chart(
                [{"for": "mean", "keys": ["m1", "m2"], "label": "Rows"}],
                series=MEMBER_SERIES[:1],
                extra=' group_key="g"',
            ),
            "LineChart.members cannot be combined with group_key",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "g"], "label": "Rows"}]),
            "LineChart members column g must be a finite number",
        ),
        (
            member_chart([{"for": "mean", "keys": ["m1", "m9"], "label": "Rows"}]),
            "Unknown field 'm9'",
        ),
    ],
    ids=[
        "bar_chart",
        "template",
        "no_entries",
        "three_entries",
        "extra_key",
        "undeclared_series",
        "repeated_series",
        "one_key",
        "too_many_keys",
        "repeated_key",
        "series_key",
        "label_key",
        "band_column",
        "shared_between_entries",
        "blank_label",
        "long_label",
        "group_key",
        "non_numeric_value",
        "unknown_column",
    ],
)
async def test_member_rules_are_fed_back(persisted, tag, expected):
    await assert_fed_back(persisted, tag, expected)


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([{"type": "event", "at": "2026-03-02", "label": "Launch"}], "is outside the data's range"),
        ([{"type": "range", "from": "2025-06-02", "to": "2025-03-03", "label": "Promo"}], "needs from before to"),
        ([{"type": "target", "value": 10_000_000, "label": "Goal"}], "is far outside the data"),
        ([{"type": "event", "at": "2025-06-02", "label": "x" * 41}], "label must be plain text of 1-40 characters"),
        ([{"type": "note", "at": "2025-06-02", "label": "Hmm"}], 'Chart annotations must be one of: {"type":"event"'),
        (
            [{"type": "event", "at": "2025-06-02", "label": "Launch", "color": "red"}],
            "Chart annotations must be one of",
        ),
        (
            [{"type": "event", "at": "2025-06-02T00:00:00+00:00", "label": "Launch"}],
            "must not carry a UTC offset; the period labels have none",
        ),
    ],
    ids=[
        "at_out_of_range",
        "from_not_before_to",
        "far_target",
        "label_too_long",
        "unknown_type",
        "extra_key",
        "offset_on_a_local_axis",
    ],
)
async def test_annotation_rules_on_a_time_axis_are_fed_back(persisted, entries, expected):
    weekly = sales_timeseries("week", "2025-01-01", "2025-12-31", "none", False)["rows"]
    tag = (
        f"<chart kind='line' {rows_attribute(weekly)} label_key=\"period\" {SERIES_REVENUE} "
        f"{annotations_attribute(entries)} />"
    )
    await assert_fed_back(persisted, tag, expected)


async def test_local_annotation_on_an_offset_time_axis_is_fed_back(persisted):
    rows = [{"at": f"2025-06-0{day}T00:00:00+00:00", "revenue": 100 + day} for day in range(1, 9)]
    marker = annotations_attribute([{"type": "event", "at": "2025-06-03T00:00:00", "label": "Deploy"}])
    await assert_fed_back(
        persisted,
        f"<chart kind='line' {rows_attribute(rows)} label_key=\"at\" {SERIES_REVENUE} {marker} />",
        "Chart annotation at '2025-06-03T00:00:00' needs a UTC offset like the at labels",
    )


CATEGORY_ROWS = [{"label": "North", "deals": 12}, {"label": "South", "deals": 8}, {"label": "West", "deals": 15}]


@pytest.mark.parametrize(
    ("rows", "entries", "expected"),
    [
        (
            CATEGORY_ROWS,
            [{"type": "event", "at": ["South"], "label": "New rep"}],
            "at ['South'] must equal an existing",
        ),
        (CATEGORY_ROWS, [{"type": "event", "at": {"South": 1}, "label": "New rep"}], "must equal an existing label"),
        (
            CATEGORY_ROWS,
            [{"type": "range", "from": ["North"], "to": "West", "label": "Pilot"}],
            "from ['North'] must equal an existing label value",
        ),
        (
            [*CATEGORY_ROWS[:2], {"label": "West", "deals": 10**400}],
            [{"type": "target", "value": 14, "label": "Quota"}],
            "BarChart series deals must be a finite number",
        ),
    ],
    ids=["list_at", "object_at", "list_from", "row_beyond_float_range"],
)
async def test_malformed_categorical_annotations_and_rows_are_fed_back(persisted, rows, entries, expected):
    deals = 'series=\'[{"key":"deals","label":"Deals"}]\''
    tag = f"<chart kind='bar' {rows_attribute(rows)} {deals} {annotations_attribute(entries)} />"
    await assert_fed_back(persisted, tag, expected)


async def test_scatter_markers_match_the_saved_groups(persisted):
    spec = {
        "kind": "scatter",
        "rows": [{"label": 2, "sales": 4, "region": "West"}, {"label": 3, "sales": 5, "region": "East"}],
        "series": [{"key": "sales", "label": "Sales"}],
        "group_key": "region",
        "auto_markers": True,
        "markers": [{"key": "East", "shape": "triangle"}],
    }
    for key, shape, error in [("sales", "square", "marker keys"), ("West", "hex", "marker shape")]:
        invalid = {**spec, "markers": [{"key": key, "shape": shape}]}
        await assert_fed_back(persisted, f"<chart>{json.dumps(invalid)}</chart>", error)
    middleware, _ = await stream(f"<chart>{json.dumps(spec)}</chart>")
    assert middleware.generation_feedback is None
    saved = persisted[0].content
    assert saved["markers"] == spec["markers"]
    assert saved["auto_markers"] is True


async def test_retired_chart_view_requests_correction_instead_of_leaking_markup():
    tag = '<bar_chart title="Dev retest" x="Alpha,Beta" y="3,5" />'
    middleware = ArtifactMiddleware(
        conversation_id="conv_chart_rules", message_id="part_chart_rules", allowed_artifact_types=frozenset({"chart"})
    )
    output = [await middleware.process_chunk(char) for char in tag]
    assert "".join(output) + await middleware.flush() == ""
    assert middleware.rejected_output == tag
    assert middleware.generation_feedback is not None
    assert "load_artifact_spec" in middleware.generation_feedback
    assert '"kind":"bar"' in middleware.generation_feedback

    example = f"Example: `{tag}`"
    literal, rendered = await stream(example)
    assert rendered == example
    assert literal.generation_feedback is None
