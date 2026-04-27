"""Unit tests for the magazine chart renderer.

All renderers are pure functions returning SVG strings composed with Python
f-strings. Tests exercise real output — there is no mocking.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from framework.streaming.magazine_chart_renderer import (
    SUPPORTED_CHART_TYPES,
    render_bar,
    render_chart,
    render_donut,
    render_gauge,
    render_sparkline,
    render_word_cloud,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _assert_valid_svg(svg: str) -> ET.Element:
    """Parse the SVG and return the root element. Raises on invalid XML."""
    return ET.fromstring(svg)


class TestSparkline:
    def test_happy_path_seven_points(self):
        svg = render_sparkline([3, 5, 4, 7, 6, 8, 10])
        root = _assert_valid_svg(svg)
        assert root.tag.endswith("svg")
        # End dot must land at the last computed x/y.
        circles = [el for el in root.iter() if el.tag.endswith("circle")]
        assert circles, "sparkline must emit the end-dot circle"
        last = circles[-1]
        # Max value (10) at index 6 → y at top (5), x at right edge (300).
        assert float(last.attrib["cx"]) == pytest.approx(300.0)
        assert float(last.attrib["cy"]) == pytest.approx(5.0)

    def test_single_point_centers_on_viewbox(self):
        svg = render_sparkline([42])
        _assert_valid_svg(svg)
        # Single point goes at x=150 (viewBox midpoint) and y=midpoint (37.5).
        assert "150,37.5" in svg

    def test_flat_series_draws_at_midline(self):
        svg = render_sparkline([5, 5, 5, 5])
        _assert_valid_svg(svg)
        # All y coords collapse to the midpoint when min == max.
        assert "0,37.5" in svg and "100,37.5" in svg and "200,37.5" in svg and "300,37.5" in svg

    def test_empty_values_raises(self):
        with pytest.raises(ValueError, match="non-empty"):
            render_sparkline([])

    def test_non_list_raises(self):
        with pytest.raises(ValueError, match="must be a list"):
            render_sparkline("not a list")  # type: ignore[arg-type]

    def test_nan_value_raises(self):
        with pytest.raises(ValueError, match="finite"):
            render_sparkline([1, 2, float("nan")])

    def test_infinity_value_raises(self):
        with pytest.raises(ValueError, match="finite"):
            render_sparkline([1, float("inf"), 3])

    def test_non_numeric_raises(self):
        with pytest.raises(ValueError, match="must be a number"):
            render_sparkline([1, "2", 3])  # type: ignore[list-item]


class TestDonut:
    def test_three_segments(self):
        svg = render_donut(
            [
                {"label": "meetings", "value": 45},
                {"label": "emails", "value": 30},
                {"label": "other", "value": 25},
            ]
        )
        root = _assert_valid_svg(svg)
        assert root.tag.endswith("svg")
        # 45% of 440 = 198; first segment dasharray should start with "198".
        assert "198 440" in svg
        # 30% → 132; 25% → 110.
        assert "132 440" in svg
        assert "110 440" in svg
        # Center total text reflects the summed integer value.
        assert ">100<" in svg

    def test_label_is_total_not_first_segment(self):
        """The label under the center number describes the pie as a whole.

        Using the first segment's label would misread the donut — "100 /
        meetings" implies the total is 100 meetings when really it's
        100 mixed items.
        """
        svg = render_donut([{"label": "meetings", "value": 45}, {"label": "emails", "value": 55}])
        assert ">total<" in svg
        assert ">meetings<" not in svg

    def test_single_segment(self):
        svg = render_donut([{"label": "complete", "value": 1}])
        _assert_valid_svg(svg)
        # Single segment occupies the full circumference.
        assert "440 440" in svg

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="non-empty"):
            render_donut([])

    def test_too_many_segments_raises(self):
        with pytest.raises(ValueError, match="at most 3"):
            render_donut([{"label": "a", "value": 1}] * 4)

    def test_zero_total_raises(self):
        with pytest.raises(ValueError, match="sum to > 0"):
            render_donut([{"label": "a", "value": 0}, {"label": "b", "value": 0}])

    def test_list_of_numbers_rejected(self):
        with pytest.raises(ValueError, match="must be a dict"):
            render_donut([45, 30, 25])  # type: ignore[list-item]

    def test_negative_value_rejected(self):
        with pytest.raises(ValueError, match=">= 0"):
            render_donut([{"label": "a", "value": -1}])

    def test_nan_value_rejected(self):
        with pytest.raises(ValueError, match="finite"):
            render_donut([{"label": "a", "value": float("nan")}])


class TestBar:
    def test_four_bars(self):
        svg = render_bar(
            [
                {"label": "Discovery", "value": 12},
                {"label": "Proposal", "value": 8},
                {"label": "Negotiation", "value": 5},
                {"label": "Closed", "value": 3},
            ]
        )
        root = _assert_valid_svg(svg)
        assert root.tag.endswith("svg")
        # Tallest bar (12) fills the 160-px range → height=160, y=20.
        assert 'height="160"' in svg
        assert 'y="20"' in svg or 'y="20" ' in svg
        # Labels appear verbatim.
        assert ">Discovery<" in svg and ">Closed<" in svg

    def test_single_bar_fills_first_slot(self):
        svg = render_bar([{"label": "Solo", "value": 10}])
        _assert_valid_svg(svg)
        assert ">Solo<" in svg
        # Remaining three slots collapse to zero-height bars.
        assert svg.count('height="0"') == 3

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="non-empty"):
            render_bar([])

    def test_too_many_bars_rejected(self):
        with pytest.raises(ValueError, match="at most 4"):
            render_bar([{"label": "a", "value": 1}] * 5)

    def test_missing_label_rejected(self):
        with pytest.raises(ValueError, match="non-empty string"):
            render_bar([{"label": "", "value": 5}])

    def test_wrong_shape_rejected(self):
        with pytest.raises(ValueError, match="must be a dict"):
            render_bar([10, 20, 30])  # type: ignore[list-item]

    def test_all_zero_values_rejected(self):
        with pytest.raises(ValueError, match="value > 0"):
            render_bar([{"label": "a", "value": 0}, {"label": "b", "value": 0}])


class TestGauge:
    def test_happy_path_renders_health_score(self):
        svg = render_gauge(72, value="72", label="Health Score", color="#22c55e")
        root = _assert_valid_svg(svg)
        assert root.tag.endswith("svg")
        # 72% of 251 ≈ 180.72.
        assert "180.72 251" in svg
        assert ">72<" in svg
        assert ">Health Score<" in svg
        assert "#22c55e" in svg

    def test_defaults_pick_color_band(self):
        svg_good = render_gauge(80)
        svg_warn = render_gauge(50)
        svg_risk = render_gauge(20)
        assert "#22c55e" in svg_good
        assert "#f59e0b" in svg_warn
        assert "#ef4444" in svg_risk

    def test_zero_percent(self):
        svg = render_gauge(0)
        _assert_valid_svg(svg)
        assert "0 251" in svg

    def test_hundred_percent(self):
        svg = render_gauge(100)
        _assert_valid_svg(svg)
        assert "251 251" in svg

    def test_out_of_range_rejected(self):
        with pytest.raises(ValueError, match=r"\[0, 100\]"):
            render_gauge(150)
        with pytest.raises(ValueError, match=r"\[0, 100\]"):
            render_gauge(-5)

    def test_nan_percent_rejected(self):
        with pytest.raises(ValueError, match="finite"):
            render_gauge(float("nan"))

    def test_non_string_label_rejected(self):
        with pytest.raises(ValueError, match="label must be a string"):
            render_gauge(50, label=123)  # type: ignore[arg-type]


class TestWordCloud:
    def test_six_words(self):
        svg = render_word_cloud(
            [
                {"text": "VP Engineering", "size": 10, "fill": "var(--accent)"},
                {"text": "CTO", "size": 8, "fill": "var(--accent)"},
                {"text": "Engineer", "size": 4},
                {"text": "PM", "size": 3},
                {"text": "Designer", "size": 2},
                {"text": "Analyst", "size": 1},
            ]
        )
        root = _assert_valid_svg(svg)
        assert root.tag.endswith("svg")
        assert ">VP Engineering<" in svg and ">CTO<" in svg
        assert "var(--accent)" in svg

    def test_single_word_renders_at_midpoint(self):
        svg = render_word_cloud([{"text": "Solo"}])
        _assert_valid_svg(svg)
        assert ">Solo<" in svg
        # Font-size collapses to midpoint when only one weight exists.
        assert 'font-size="23"' in svg

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="non-empty"):
            render_word_cloud([])

    def test_too_many_words_rejected(self):
        with pytest.raises(ValueError, match="at most 6"):
            render_word_cloud([{"text": "a"}] * 7)

    def test_non_string_text_rejected(self):
        with pytest.raises(ValueError, match="non-empty string"):
            render_word_cloud([{"text": ""}])

    def test_wrong_shape_rejected(self):
        with pytest.raises(ValueError, match="must be a dict"):
            render_word_cloud(["title1", "title2"])  # type: ignore[list-item]

    def test_nan_size_rejected(self):
        with pytest.raises(ValueError, match="finite"):
            render_word_cloud([{"text": "X", "size": float("nan")}])


class TestSvgInjectionIsEscaped:
    """Labels, text, and colors come from cached tool results that ultimately
    originate from CRM data. If any of that ever carries ``</text><script>``
    style payloads, we need it rendered as inert character data inside the
    sandboxed iframe, not parsed as active markup."""

    def test_bar_label_is_escaped(self):
        svg = render_bar([{"label": "<script>alert(1)</script>", "value": 10}])
        assert "<script>" not in svg
        assert "&lt;script&gt;" in svg

    def test_gauge_label_is_escaped(self):
        svg = render_gauge(50, label='"><script>alert(1)</script>')
        assert "<script>" not in svg
        assert "&lt;script&gt;" in svg
        assert "&quot;" in svg  # the opening quote-break attempt

    def test_gauge_value_is_escaped(self):
        svg = render_gauge(50, value="<evil>")
        assert "<evil>" not in svg
        assert "&lt;evil&gt;" in svg

    def test_gauge_color_is_escaped(self):
        # Attacker tries to break out of the stroke="..." attribute.
        svg = render_gauge(50, color='red"><script>x</script>')
        assert "<script>" not in svg
        assert "&quot;" in svg

    def test_word_cloud_text_is_escaped(self):
        svg = render_word_cloud([{"text": "<script>alert(1)</script>"}])
        assert "<script>" not in svg
        assert "&lt;script&gt;" in svg

    def test_word_cloud_fill_is_escaped(self):
        svg = render_word_cloud([{"text": "VP", "fill": 'red"><script>x</script>'}])
        assert "<script>" not in svg
        assert "&quot;" in svg


class TestRenderChartDispatch:
    def test_supported_types_cover_all_renderers(self):
        assert {"sparkline", "donut", "bar", "gauge", "word_cloud"} == SUPPORTED_CHART_TYPES

    def test_sparkline_dispatch_from_list(self):
        svg = render_chart("sparkline", [1, 2, 3])
        assert svg is not None and "<svg" in svg

    def test_sparkline_dispatch_from_dict(self):
        svg = render_chart("sparkline", {"values": [1, 2, 3]})
        assert svg is not None and "<svg" in svg

    def test_sparkline_dispatch_from_trajectory_alias(self):
        svg = render_chart("sparkline", {"trajectory": [20, 30, 25, 40]})
        assert svg is not None and "<svg" in svg

    def test_donut_dispatch_from_dict(self):
        svg = render_chart("donut", {"segments": [{"label": "a", "value": 1}]})
        assert svg is not None and "<svg" in svg

    def test_bar_dispatch_from_dict(self):
        svg = render_chart("bar", {"items": [{"label": "X", "value": 5}]})
        assert svg is not None and "<svg" in svg

    def test_gauge_dispatch_from_scalar(self):
        svg = render_chart("gauge", 80)
        assert svg is not None and "<svg" in svg

    def test_gauge_dispatch_from_dict(self):
        svg = render_chart("gauge", {"percent": 65, "value": "65", "label": "Score"})
        assert svg is not None and "<svg" in svg

    def test_gauge_dispatch_from_account_health_shape(self):
        svg = render_chart("gauge", {"health_score": 72, "risk_level": "medium"})
        assert svg is not None
        assert ">72<" in svg
        assert ">Health<" in svg

    def test_gauge_dispatch_from_churn_shape(self):
        svg = render_chart("gauge", {"churn_score": 31, "risk_band": "low"})
        assert svg is not None
        assert ">31%<" in svg
        assert ">Churn<" in svg
        assert "#22c55e" in svg

        high_risk_svg = render_chart("gauge", {"churn_score": 84, "risk_band": "high"})
        assert high_risk_svg is not None
        assert "#ef4444" in high_risk_svg

    def test_gauge_dispatch_ignores_extra_fields(self):
        """Tool results commonly carry metadata (timestamps, sources). Extra
        keys must not crash the gauge — a ``**data`` unpack would raise
        ``TypeError: unexpected keyword argument`` and the whole chart would
        silently disappear."""
        svg = render_chart(
            "gauge",
            {"percent": 75, "label": "Health", "computed_at": "2026-04-24", "source": "healthCheck"},
        )
        assert svg is not None
        assert ">Health<" in svg

    def test_word_cloud_dispatch_from_list(self):
        svg = render_chart("word_cloud", [{"text": "VP"}])
        assert svg is not None and "<svg" in svg

    def test_unknown_chart_type_returns_none(self):
        svg = render_chart("pie_chart", [1, 2, 3])
        assert svg is None

    def test_invalid_data_returns_none(self):
        svg = render_chart("donut", [{"label": "a", "value": "not a number"}])
        assert svg is None

    def test_empty_data_returns_none(self):
        assert render_chart("sparkline", []) is None

    def test_missing_field_returns_none(self):
        # render_sparkline receives list, but dispatch with dict missing 'values' fails KeyError
        assert render_chart("sparkline", {}) is None
