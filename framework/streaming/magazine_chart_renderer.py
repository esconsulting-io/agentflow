"""
Server-side chart renderer for the ``<magazine>`` artifact's ``chart-slot`` divs.

The account-magazine skill teaches two paths for embedding SVG charts:

1. **Inline data** — the LLM loads a template from ``skills/account-magazine/charts/``
   and substitutes ``DATA_*`` placeholders itself. Used for trivial charts where
   the geometry math is obvious (single-value gauges, ≤3-segment donuts).

2. **Cache-ref data** — the LLM emits
   ``<div class="chart-slot" data-chart="<type>" data-ref="cr_..."></div>``
   and this module resolves the cache ref to real values and substitutes them
   into the same SVG templates. Used for anything where the LLM shouldn't
   be doing arithmetic (sparklines, word clouds, computed proportions).

The SVG templates under ``skills/account-magazine/charts/*.svg`` are the single
source of truth for geometry and styling — this module only computes values
and substitutes placeholders.
"""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_CHARTS_DIR = Path(__file__).resolve().parents[2] / "skills" / "account-magazine" / "charts"
_HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")


def _load_template(filename: str) -> str:
    # Strip documentation comments so substitutions don't leak ``DATA_*``
    # placeholders into the final SVG (the templates show the formulas in
    # comments, which otherwise get rewritten to computed values).
    raw = (_CHARTS_DIR / filename).read_text(encoding="utf-8")
    return _HTML_COMMENT.sub("", raw).strip()


# Templates are read once at import. They live in the repo and don't change
# between requests — re-reading per chart would be wasted syscalls.
_SPARKLINE_TEMPLATE = _load_template("sparkline.svg")
_DONUT_TEMPLATE = _load_template("donut-chart.svg")
_BAR_TEMPLATE = _load_template("bar-chart.svg")
_GAUGE_TEMPLATE = _load_template("gauge.svg")
_WORD_CLOUD_TEMPLATE = _load_template("word-cloud.svg")


_SPARKLINE_VIEW_WIDTH = 300.0
_SPARKLINE_Y_TOP = 5.0
_SPARKLINE_Y_BOTTOM = 70.0

_DONUT_CIRCUMFERENCE = 440.0

_BAR_Y_TOP = 20.0
_BAR_Y_BOTTOM = 180.0
_BAR_MAX_HEIGHT = _BAR_Y_BOTTOM - _BAR_Y_TOP  # 160

_GAUGE_HALF_CIRCUMFERENCE = 251.0

# Default gauge palette — the skill can override via the ``color`` argument.
# Thresholds match the three-tier health convention used elsewhere in the app.
_GAUGE_COLOR_GOOD = "#22c55e"
_GAUGE_COLOR_WARN = "#f59e0b"
_GAUGE_COLOR_RISK = "#ef4444"


def _require_finite(value: Any, field: str) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(f"{field} must be a number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"{field} must be finite, got {f}")
    return f


def _fmt(value: float) -> str:
    """Format a float compactly for SVG coordinates — drop trailing zeros."""
    rounded = round(value, 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:g}"


def render_sparkline(values: list[float]) -> str:
    """Render a sparkline SVG with one polyline point per value.

    Geometry (from sparkline.svg): viewBox 0 0 300 80, y spans 5-70.
    For N points, x spacing = 300 / (N - 1). When every value is identical,
    the line draws flat across the vertical midpoint.
    """
    if not isinstance(values, list):
        raise ValueError(f"sparkline values must be a list, got {type(values).__name__}")
    if not values:
        raise ValueError("sparkline values must be non-empty")

    numeric = [_require_finite(v, f"values[{i}]") for i, v in enumerate(values)]

    if len(numeric) == 1:
        x_positions = [_SPARKLINE_VIEW_WIDTH / 2]
    else:
        step = _SPARKLINE_VIEW_WIDTH / (len(numeric) - 1)
        x_positions = [step * i for i in range(len(numeric))]

    v_min = min(numeric)
    v_max = max(numeric)
    value_range = v_max - v_min
    y_range = _SPARKLINE_Y_BOTTOM - _SPARKLINE_Y_TOP

    if value_range == 0:
        mid_y = _SPARKLINE_Y_TOP + y_range / 2
        y_positions = [mid_y] * len(numeric)
    else:
        y_positions = [_SPARKLINE_Y_BOTTOM - ((v - v_min) / value_range) * y_range for v in numeric]

    points_str = " ".join(f"{_fmt(x)},{_fmt(y)}" for x, y in zip(x_positions, y_positions, strict=True))
    last_x = x_positions[-1]
    last_y = y_positions[-1]

    return (
        _SPARKLINE_TEMPLATE.replace("DATA_POINTS", points_str)
        .replace("DATA_LAST_X", _fmt(last_x))
        .replace("DATA_LAST_Y", _fmt(last_y))
    )


def render_donut(segments: list[dict]) -> str:
    """Render a three-segment donut SVG.

    Geometry (from donut-chart.svg): r=70, circumference 440.
    Accepts 1-3 segments — fewer segments leave the later slots at zero dash.
    Values are normalized to a total, so callers can pass absolute counts
    or already-computed percentages.
    """
    if not isinstance(segments, list):
        raise ValueError(f"donut segments must be a list, got {type(segments).__name__}")
    if not segments:
        raise ValueError("donut segments must be non-empty")
    if len(segments) > 3:
        raise ValueError(f"donut supports at most 3 segments, got {len(segments)}")

    normalized: list[dict[str, Any]] = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise ValueError(f"segments[{i}] must be a dict, got {type(seg).__name__}")
        value = _require_finite(seg.get("value"), f"segments[{i}].value")
        if value < 0:
            raise ValueError(f"segments[{i}].value must be >= 0, got {value}")
        label = seg.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError(f"segments[{i}].label must be a string")
        normalized.append({"value": value, "label": label})

    total_value = sum(s["value"] for s in normalized)
    if total_value == 0:
        raise ValueError("donut segments must sum to > 0")

    dashes: list[float] = []
    offsets: list[float] = []
    cumulative = 0.0
    for seg in normalized:
        dash = (seg["value"] / total_value) * _DONUT_CIRCUMFERENCE
        dashes.append(dash)
        offsets.append(-cumulative)
        cumulative += dash

    # Pad missing segments with zero dash so later DATA_DASH* slots resolve cleanly.
    while len(dashes) < 3:
        dashes.append(0.0)
        offsets.append(0.0)

    total_int = int(round(total_value))
    primary_label = normalized[0]["label"]
    unit = primary_label if primary_label else "total"

    out = _DONUT_TEMPLATE
    for i, (dash, offset) in enumerate(zip(dashes, offsets, strict=True), start=1):
        out = out.replace(f"DATA_DASH{i}", _fmt(dash))
        out = out.replace(f"DATA_OFFSET{i}", _fmt(offset))
    out = out.replace("DATA_TOTAL", str(total_int))
    out = out.replace("DATA_UNIT", unit)
    return out


def render_bar(items: list[dict]) -> str:
    """Render a 4-bar chart SVG.

    Geometry (from bar-chart.svg): four fixed bar slots, y range 20-180,
    max bar height 160. Accepts 1-4 items — fewer items leave trailing slots
    at zero height. Values are scaled against the tallest bar.
    """
    if not isinstance(items, list):
        raise ValueError(f"bar items must be a list, got {type(items).__name__}")
    if not items:
        raise ValueError("bar items must be non-empty")
    if len(items) > 4:
        raise ValueError(f"bar chart supports at most 4 items, got {len(items)}")

    normalized: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{i}] must be a dict, got {type(item).__name__}")
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"items[{i}].label must be a non-empty string")
        value = _require_finite(item.get("value"), f"items[{i}].value")
        if value < 0:
            raise ValueError(f"items[{i}].value must be >= 0, got {value}")
        normalized.append({"label": label.strip(), "value": value})

    max_value = max(s["value"] for s in normalized)
    if max_value == 0:
        raise ValueError("bar items must include at least one value > 0")

    out = _BAR_TEMPLATE
    for slot in range(1, 5):
        if slot <= len(normalized):
            item = normalized[slot - 1]
            height = (item["value"] / max_value) * _BAR_MAX_HEIGHT
            y_pos = _BAR_Y_BOTTOM - height
            value_str = _fmt(item["value"])
            label = item["label"]
        else:
            height = 0.0
            y_pos = _BAR_Y_BOTTOM
            value_str = ""
            label = ""
        out = out.replace(f"DATA_Y{slot}", _fmt(y_pos))
        out = out.replace(f"DATA_H{slot}", _fmt(height))
        out = out.replace(f"DATA_V{slot}", value_str)
        out = out.replace(f"DATA_L{slot}", label)
    return out


def render_gauge(
    percent: float,
    value: str | None = None,
    label: str | None = None,
    color: str | None = None,
) -> str:
    """Render a semi-circular gauge SVG.

    Geometry (from gauge.svg): half-circumference 251. The arc length is
    ``(percent / 100) * 251``. ``value`` is the central display number
    (defaults to a rounded percent), ``label`` is the uppercase tagline,
    ``color`` is a CSS color string (defaults based on the percent value).
    """
    pct = _require_finite(percent, "percent")
    if pct < 0 or pct > 100:
        raise ValueError(f"percent must be in [0, 100], got {pct}")

    if value is not None and not isinstance(value, str):
        raise ValueError(f"value must be a string, got {type(value).__name__}")
    if label is not None and not isinstance(label, str):
        raise ValueError(f"label must be a string, got {type(label).__name__}")
    if color is not None and not isinstance(color, str):
        raise ValueError(f"color must be a string, got {type(color).__name__}")

    dash = (pct / 100.0) * _GAUGE_HALF_CIRCUMFERENCE
    display_value = value if value is not None else str(int(round(pct)))
    display_label = label if label is not None else "Score"

    if color is not None:
        arc_color = color
    elif pct >= 70:
        arc_color = _GAUGE_COLOR_GOOD
    elif pct >= 40:
        arc_color = _GAUGE_COLOR_WARN
    else:
        arc_color = _GAUGE_COLOR_RISK

    return (
        _GAUGE_TEMPLATE.replace("DATA_DASH", _fmt(dash))
        .replace("DATA_VALUE", display_value)
        .replace("DATA_LABEL", display_label)
        .replace("DATA_COLOR", arc_color)
    )


def render_word_cloud(words: list[dict]) -> str:
    """Render a word cloud SVG with up to 6 positioned text elements.

    Geometry (from word-cloud.svg): viewBox 0 0 400 140, laid out as a
    staggered 3-row grid. Font sizes scale within 14-32 px based on the
    relative ``size`` field (defaults to equal weighting). The ``fill`` key
    lets callers mark executives with the accent color; IC roles fall back
    to ``var(--text-secondary)``.
    """
    if not isinstance(words, list):
        raise ValueError(f"word_cloud words must be a list, got {type(words).__name__}")
    if not words:
        raise ValueError("word_cloud words must be non-empty")
    if len(words) > 6:
        raise ValueError(f"word_cloud supports at most 6 words, got {len(words)}")

    normalized: list[dict[str, Any]] = []
    for i, word in enumerate(words):
        if not isinstance(word, dict):
            raise ValueError(f"words[{i}] must be a dict, got {type(word).__name__}")
        text = word.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"words[{i}].text must be a non-empty string")
        raw_size = word.get("size")
        size = _require_finite(raw_size, f"words[{i}].size") if raw_size is not None else 1.0
        if size < 0:
            raise ValueError(f"words[{i}].size must be >= 0, got {size}")
        fill = word.get("fill")
        if fill is not None and not isinstance(fill, str):
            raise ValueError(f"words[{i}].fill must be a string")
        normalized.append({"text": text.strip(), "size": size, "fill": fill})

    sizes = [w["size"] for w in normalized]
    max_size = max(sizes)
    min_size = min(sizes)
    # Scale each weight into the 14-32 px font range. Equal weights collapse
    # to the midpoint so the cloud doesn't look lopsided.
    font_min = 14.0
    font_max = 32.0
    if max_size == min_size:
        font_sizes = [font_min + (font_max - font_min) / 2] * len(normalized)
    else:
        font_sizes = [font_min + ((s - min_size) / (max_size - min_size)) * (font_max - font_min) for s in sizes]

    # Staggered 3-row layout from the template comment.
    layout = [
        (80.0, 30.0),
        (220.0, 30.0),
        (340.0, 30.0),
        (120.0, 75.0),
        (280.0, 75.0),
        (200.0, 115.0),
    ]

    out = _WORD_CLOUD_TEMPLATE
    for i in range(1, 7):
        if i <= len(normalized):
            word = normalized[i - 1]
            x, y = layout[i - 1]
            fill = word["fill"] if word["fill"] is not None else "var(--text-secondary, #9ca3af)"
            out = out.replace(f"DATA_X{i}", _fmt(x))
            out = out.replace(f"DATA_Y{i}", _fmt(y))
            out = out.replace(f"DATA_SIZE{i}", _fmt(font_sizes[i - 1]))
            out = out.replace(f"DATA_FILL{i}", fill)
            out = out.replace(f"DATA_TEXT{i}", word["text"])
        else:
            out = out.replace(f"DATA_X{i}", "0")
            out = out.replace(f"DATA_Y{i}", "0")
            out = out.replace(f"DATA_SIZE{i}", "0")
            out = out.replace(f"DATA_FILL{i}", "transparent")
            out = out.replace(f"DATA_TEXT{i}", "")
    return out


_RENDERERS = {
    "sparkline": lambda data: render_sparkline(data if isinstance(data, list) else data["values"]),
    "donut": lambda data: render_donut(data if isinstance(data, list) else data["segments"]),
    "bar": lambda data: render_bar(data if isinstance(data, list) else data["items"]),
    "gauge": lambda data: render_gauge(**(data if isinstance(data, dict) else {"percent": data})),
    "word_cloud": lambda data: render_word_cloud(data if isinstance(data, list) else data["words"]),
}

SUPPORTED_CHART_TYPES = frozenset(_RENDERERS.keys())


def render_chart(chart_type: str, data: Any) -> str | None:
    """Dispatch to the right renderer based on chart_type.

    Returns the rendered SVG string on success. Returns None and logs a
    warning when the chart_type is unknown or when the underlying renderer
    raises ``ValueError`` because of bad data shape. Callers are expected
    to substitute a placeholder when None is returned.
    """
    renderer = _RENDERERS.get(chart_type)
    if renderer is None:
        logger.warning(
            f"Unknown magazine chart type {chart_type!r}",
            event="magazine.chart.render_failed",
            data={"chart_type": chart_type, "reason": "unknown_type"},
        )
        return None

    try:
        return renderer(data)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning(
            f"Failed to render {chart_type} chart: {exc}",
            event="magazine.chart.render_failed",
            data={"chart_type": chart_type, "reason": str(exc)},
        )
        return None


__all__ = [
    "SUPPORTED_CHART_TYPES",
    "render_bar",
    "render_chart",
    "render_donut",
    "render_gauge",
    "render_sparkline",
    "render_word_cloud",
]
