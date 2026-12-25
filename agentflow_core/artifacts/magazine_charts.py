"""
Server-side chart renderer for the ``<magazine>`` artifact's ``chart-slot`` divs.

Magazine authoring instructions emit

    <div class="chart-slot" data-chart="<type>" data-ref="cr_..."></div>
    <div class="chart-slot" data-chart="<type>" data-values='{"values":[...]}"></div>

for every chart on a page. The stream supplies one authorized, memoized source batch.
This module parses inline data, calls :func:`render_chart`, and splices the returned
SVG string back in. Output is self-contained: no ``<script>``, no external
references beyond the magazine's own Google Fonts ``<link>``. A downloaded
magazine works offline.

Each renderer is a small pure function returning an SVG string composed with
an f-string. No template files, no placeholder syntax, no load-time caching —
the chart geometry and styling live next to the math that drives them.

Typography is locked to ``Inter, Arial, sans-serif`` so magazine charts read
as the same object as the charts a chat client renders elsewhere. Colors and text fills inherit
from the magazine theme via CSS variables so charts stay cohesive with the
spread they appear on.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import html
import json
import math
import re
from typing import Any

from agentflow_core.artifacts.markers import HTML_ATTRIBUTE_PATTERN, RESULT_CACHE_ID_PATTERN, json_for_xml
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data

logger = get_logger()

_FONT_STACK = "Inter, Arial, sans-serif"


def _esc(value: str) -> str:
    """Escape a string for safe interpolation into SVG text / attribute values.

    Caller-supplied labels, colors, and text (from cached tool results that
    ultimately come from CRM data) are interpolated raw into the SVG. Without
    escaping, a label containing ``</text><foreignObject>...`` could break
    out of its element and inject active content inside the sandboxed
    iframe. ``html.escape`` with ``quote=True`` covers both text and
    attribute contexts.
    """
    return html.escape(value, quote=True)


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


def render_sparkline(values: object) -> str:
    """Render a sparkline SVG with one polyline point per value.

    Geometry: viewBox 0 0 300 80, y spans 5-70. For N points x spacing is
    300 / (N - 1). A single point centers at x=150; a flat series draws at
    the vertical midpoint.
    """
    if not isinstance(values, list):
        raise ValueError(f"sparkline values must be a list, got {type(values).__name__}")
    if not values:
        raise ValueError("sparkline values must be non-empty")

    numeric = [_require_finite(v, f"values[{i}]") for i, v in enumerate(values)]

    view_w, y_top, y_bot = 300.0, 5.0, 70.0
    y_range = y_bot - y_top

    if len(numeric) == 1:
        xs = [view_w / 2]
    else:
        step = view_w / (len(numeric) - 1)
        xs = [step * i for i in range(len(numeric))]

    v_min, v_max = min(numeric), max(numeric)
    if v_max == v_min:
        ys = [y_top + y_range / 2] * len(numeric)
    else:
        ys = [y_bot - ((v - v_min) / (v_max - v_min)) * y_range for v in numeric]

    points = " ".join(f"{_fmt(x)},{_fmt(y)}" for x, y in zip(xs, ys, strict=True))
    last_x = _fmt(xs[-1])
    last_y = _fmt(ys[-1])

    return f"""<svg viewBox="0 0 300 80" xmlns="http://www.w3.org/2000/svg" style="width:100%; max-width:300px;">
  <defs>
    <linearGradient id="sparkFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="var(--accent, #4361ee)" stop-opacity="0.3" />
      <stop offset="100%" stop-color="var(--accent, #4361ee)" stop-opacity="0" />
    </linearGradient>
  </defs>
  <polygon points="{points} 300,75 0,75" fill="url(#sparkFill)" />
  <polyline points="{points}" fill="none" stroke="var(--accent, #4361ee)"
    stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" />
  <circle cx="{last_x}" cy="{last_y}" r="4" fill="var(--accent, #4361ee)" />
</svg>"""


def render_donut(segments: list[dict]) -> str:
    """Render a donut SVG with up to 3 segments.

    Geometry: r=70, circumference 440. Fewer than 3 segments leaves later
    slots at zero dash. Values are normalized to the total so callers can
    pass absolute counts or already-computed percentages.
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
        dash = (seg["value"] / total_value) * 440.0
        dashes.append(dash)
        offsets.append(-cumulative)
        cumulative += dash
    while len(dashes) < 3:
        dashes.append(0.0)
        offsets.append(0.0)

    total_int = int(round(total_value))
    # Draw in reverse so seg-1 paints last (on top). SVG is painter's-order.
    segment_svg = "\n".join(
        f'  <circle class="donut-segment seg-{i}" cx="100" cy="100" r="70"\n'
        f'    stroke-dasharray="{_fmt(dashes[i - 1])} 440" stroke-dashoffset="{_fmt(offsets[i - 1])}"\n'
        f'    transform="rotate(-90 100 100)" />'
        for i in (3, 2, 1)
    )

    return f"""<svg viewBox="0 0 200 200" xmlns="http://www.w3.org/2000/svg" style="width:100%; max-width:200px;">
  <style>
    .donut-segment {{ fill: none; stroke-width: 28; }}
    .seg-1 {{ stroke: var(--accent, #4361ee); }}
    .seg-2 {{ stroke: var(--accent-muted, rgba(67,97,238,0.4)); }}
    .seg-3 {{ stroke: var(--text-secondary, #6b7280); opacity: 0.5; }}
    .donut-center {{
      fill: var(--text-primary, #fff); font-family: {_FONT_STACK};
      font-size: 28px; font-weight: 900;
      text-anchor: middle; dominant-baseline: central;
    }}
    .donut-label {{
      fill: var(--text-secondary, #9ca3af); font-family: {_FONT_STACK};
      font-size: 10px; text-anchor: middle;
    }}
  </style>
  <circle cx="100" cy="100" r="70" fill="none"
    stroke="var(--text-secondary, #6b7280)" stroke-width="28" opacity="0.1" />
{segment_svg}
  <text class="donut-center" x="100" y="96">{total_int}</text>
  <text class="donut-label" x="100" y="116">total</text>
</svg>"""


def render_bar(items: list[dict]) -> str:
    """Render a bar chart with up to 4 bars.

    Geometry: four fixed slots at rect-x = 30, 120, 210, 300 (each 60px
    wide). Y range 20-180, max bar height 160. Values scaled against the
    tallest bar. Fewer than 4 items leaves trailing slots at zero height
    with empty labels.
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

    slots: list[tuple[str, str, str, str]] = []  # (y_pos, height, value_text, label)
    for slot in range(4):
        if slot < len(normalized):
            item = normalized[slot]
            height = (item["value"] / max_value) * 160.0
            slots.append((_fmt(180.0 - height), _fmt(height), _fmt(item["value"]), _esc(item["label"])))
        else:
            slots.append(("180", "0", "", ""))

    rect_xs = (30, 120, 210, 300)
    text_xs = (60, 150, 240, 330)
    bars = "\n".join(
        f'  <rect class="bar" x="{rect_xs[i]}" y="{slots[i][0]}" width="60" height="{slots[i][1]}" rx="4" />\n'
        f'  <text class="bar-value" x="{text_xs[i]}" y="{slots[i][0]}" dy="-6">{slots[i][2]}</text>\n'
        f'  <text class="bar-label" x="{text_xs[i]}" y="195">{slots[i][3]}</text>'
        for i in range(4)
    )

    return f"""<svg viewBox="0 0 400 200" xmlns="http://www.w3.org/2000/svg" style="width:100%; max-width:400px;">
  <style>
    .bar {{ fill: var(--accent, #4361ee); opacity: 0.85; }}
    .bar:hover {{ opacity: 1; }}
    .bar-label {{
      fill: var(--text-secondary, #9ca3af); font-family: {_FONT_STACK};
      font-size: 11px; text-anchor: middle;
    }}
    .bar-value {{
      fill: var(--text-primary, #ffffff); font-family: {_FONT_STACK};
      font-size: 14px; font-weight: 700; text-anchor: middle;
    }}
  </style>
{bars}
</svg>"""


# Default gauge color bands — callers can override via the ``color`` arg.
# Thresholds match the three-tier health convention used elsewhere in the app.
_GAUGE_COLOR_GOOD = "#22c55e"
_GAUGE_COLOR_WARN = "#f59e0b"
_GAUGE_COLOR_RISK = "#ef4444"


def _churn_gauge_color(churn_score: Any) -> str:
    pct = _require_finite(churn_score, "churn_score")
    if pct >= 70:
        return _GAUGE_COLOR_RISK
    if pct >= 40:
        return _GAUGE_COLOR_WARN
    return _GAUGE_COLOR_GOOD


def render_gauge(
    percent: float,
    value: str | None = None,
    label: str | None = None,
    color: str | None = None,
) -> str:
    """Render a semi-circular gauge SVG.

    Geometry: half-circumference 251. Arc length is ``(percent/100) * 251``.
    ``value`` is the central display number (defaults to a rounded percent).
    ``label`` is the uppercase caption (defaults to "Score"). ``color`` is
    a CSS color string — defaults to a band based on the percent value.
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

    dash = _fmt((pct / 100.0) * 251.0)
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

    return f"""<svg viewBox="0 0 200 130" xmlns="http://www.w3.org/2000/svg" style="width:100%; max-width:200px;">
  <style>
    .gauge-bg {{
      fill: none; stroke: var(--text-secondary, #6b7280);
      stroke-width: 16; opacity: 0.15;
    }}
    .gauge-fill {{
      fill: none; stroke-width: 16; stroke-linecap: round;
      transition: stroke-dasharray 1s ease;
    }}
    .gauge-value {{
      fill: var(--text-primary, #fff); font-family: {_FONT_STACK};
      font-size: 36px; font-weight: 900; text-anchor: middle;
    }}
    .gauge-label {{
      fill: var(--text-secondary, #9ca3af); font-family: {_FONT_STACK};
      font-size: 11px; text-anchor: middle;
      text-transform: uppercase; letter-spacing: 0.1em;
    }}
  </style>
  <path class="gauge-bg" d="M 20 110 A 80 80 0 0 1 180 110" />
  <path class="gauge-fill" d="M 20 110 A 80 80 0 0 1 180 110"
    stroke="{_esc(arc_color)}" stroke-dasharray="{dash} 251" />
  <text class="gauge-value" x="100" y="100">{_esc(display_value)}</text>
  <text class="gauge-label" x="100" y="122">{_esc(display_label)}</text>
</svg>"""


# Staggered 3-row grid for word-cloud positions (up to 6 slots).
_WORD_CLOUD_LAYOUT = (
    (80.0, 30.0),
    (220.0, 30.0),
    (340.0, 30.0),
    (120.0, 75.0),
    (280.0, 75.0),
    (200.0, 115.0),
)
_WORD_CLOUD_CLASSES = ("wc-exec", "wc-ic", "wc-exec", "wc-ic", "wc-ic", "wc-exec")


def render_word_cloud(words: list[dict]) -> str:
    """Render a word cloud SVG with up to 6 positioned text elements.

    Geometry: viewBox 0 0 400 140, staggered 3-row grid. Font sizes scale
    within 14-32 px based on the relative ``size`` field (defaults to equal
    weighting). ``fill`` lets callers mark executives with the accent color;
    IC roles fall back to ``var(--text-secondary)``.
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
    max_size, min_size = max(sizes), min(sizes)
    font_min, font_max = 14.0, 32.0
    if max_size == min_size:
        font_sizes = [font_min + (font_max - font_min) / 2] * len(normalized)
    else:
        font_sizes = [font_min + ((s - min_size) / (max_size - min_size)) * (font_max - font_min) for s in sizes]

    lines: list[str] = []
    for i, word in enumerate(normalized):
        x, y = _WORD_CLOUD_LAYOUT[i]
        fill = word["fill"] if word["fill"] is not None else "var(--text-secondary, #9ca3af)"
        cls = _WORD_CLOUD_CLASSES[i]
        lines.append(
            f'  <text class="wc-word {cls}" x="{_fmt(x)}" y="{_fmt(y)}" '
            f'font-size="{_fmt(font_sizes[i])}" fill="{_esc(fill)}">{_esc(word["text"])}</text>'
        )
    text_elements = "\n".join(lines)

    return f"""<svg viewBox="0 0 400 140" xmlns="http://www.w3.org/2000/svg" style="width:100%; max-width:400px;">
  <style>
    .wc-word {{ font-family: {_FONT_STACK}; text-anchor: middle; dominant-baseline: central; opacity: 0.9; }}
    .wc-word:hover {{ opacity: 1; }}
    .wc-exec {{ font-weight: 700; }}
    .wc-ic {{ font-weight: 400; }}
  </style>
{text_elements}
</svg>"""


_GAUGE_KWARGS = ("percent", "value", "label", "color")


def _sparkline_dispatch(data: Any) -> str:
    if isinstance(data, list):
        values = data
    elif isinstance(data, dict):
        values = data.get("values", data.get("trajectory"))
    else:
        values = data
    return render_sparkline(values)


def _gauge_dispatch(data: Any) -> str:
    # Tool results feeding a gauge commonly carry extra metadata (timestamps,
    # source attribution). Filter to the kwargs render_gauge accepts so the
    # chart renders instead of disappearing on an unexpected-keyword error.
    if isinstance(data, dict):
        kwargs = {k: data[k] for k in _GAUGE_KWARGS if k in data}
        if "percent" not in kwargs:
            if "health_score" in data:
                kwargs["percent"] = data["health_score"]
                kwargs.setdefault("value", str(data["health_score"]))
                kwargs.setdefault("label", "Health")
            elif "churn_score" in data:
                kwargs["percent"] = data["churn_score"]
                kwargs.setdefault("value", f"{data['churn_score']}%")
                kwargs.setdefault("label", "Churn")
                kwargs.setdefault("color", _churn_gauge_color(data["churn_score"]))
    else:
        kwargs = {"percent": data}
    return render_gauge(**kwargs)


_RENDERERS = {
    "sparkline": _sparkline_dispatch,
    "donut": lambda data: render_donut(data if isinstance(data, list) else data["segments"]),
    "bar": lambda data: render_bar(data if isinstance(data, list) else data["items"]),
    "gauge": _gauge_dispatch,
    "word_cloud": lambda data: render_word_cloud(data if isinstance(data, list) else data["words"]),
}

SUPPORTED_CHART_TYPES = frozenset(_RENDERERS.keys())


def render_chart(chart_type: str, data: Any) -> str | None:
    """Dispatch to the right renderer based on ``chart_type``.

    Returns the rendered SVG string on success, or ``None`` (with a warning
    log) when the chart_type is unknown or the underlying renderer raises
    because of bad data shape. Callers substitute a placeholder for None.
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
            f"Failed to render {chart_type} chart",
            event="magazine.chart.render_failed",
            data={"chart_type": chart_type, **exception_log_data(exc)},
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


_MAGAZINE_DATA_REF_PATTERN = re.compile(r'\bdata-ref=(["\'])(cr_[a-f0-9]+)\1', re.IGNORECASE)

_MAGAZINE_CHART_SLOT_PATTERN = re.compile(
    r"<div\s+"
    r"(?P<attrs>"
    r"(?=[^>]*\bclass\s*=)"
    r"(?=[^>]*\bdata-chart\s*=)"
    r"(?=[^>]*(?:\bdata-ref\s*=\s*['\"]cr_[a-f0-9]+['\"]|\bdata-values\s*=))"
    r"[^>]*"
    r")>\s*</div>",
    re.IGNORECASE,
)

_CHART_SLOT_PLACEHOLDER = (
    '<svg viewBox="0 0 300 80" xmlns="http://www.w3.org/2000/svg" '
    'role="img" aria-label="chart unavailable" '
    'style="width:100%;max-width:300px;opacity:0.3;">'
    '<rect x="0" y="0" width="300" height="80" fill="none" stroke="currentColor" '
    'stroke-width="1" stroke-dasharray="4 4" /></svg>'
)


def _parse_html_attrs(attr_text: str) -> dict[str, str]:
    """Parse a small HTML attribute list.

    This is intentionally narrow: magazine chart slots only need quoted
    attributes on a single opening ``div``. Entity-unescaping lets the model
    safely use JSON in ``data-values`` without the renderer seeing HTML
    entities as literal data.
    """
    return {m.group(1).lower(): html.unescape(m.group(3)) for m in HTML_ATTRIBUTE_PATTERN.finditer(attr_text)}


def _has_class_token(attrs: dict[str, str], token: str) -> bool:
    return token in attrs.get("class", "").split()


def _resolve_chart_slots(output: str, data_by_id: Mapping[str, Any]) -> str:
    """Replace magazine chart-slot blocks with inline, server-rendered SVG.

    Supported data sources:
    - ``data-ref="cr_..."``: fetch cached tool data.
    - ``data-values='{"values":[...]}'``: render a small derived payload
      the agent computed from direct tool output.

    Best-effort: when the whole ``<magazine>`` tag is buffered, chart slots
    resolve once the closing tag arrives. Slots that appear split across
    unbuffered chunks pass through unchanged rather than blocking the stream.
    Cache lookups are memoized across the stream so the same cache ref costs
    one round-trip, even when referenced by multiple slots.
    """
    matches = list(_MAGAZINE_CHART_SLOT_PATTERN.finditer(output))
    if not matches:
        return output

    specs: list[dict[str, Any]] = []
    for m in matches:
        attrs = _parse_html_attrs(m.group("attrs"))
        chart_type = attrs.get("data-chart", "").strip().lower()
        cache_id = attrs.get("data-ref", "")
        inline_values = attrs.get("data-values")

        if not _has_class_token(attrs, "chart-slot") or not chart_type:
            specs.append({"match": m, "skip": True})
            continue

        inline_data: Any = None
        inline_error: str | None = None
        valid_cache_id = cache_id if RESULT_CACHE_ID_PATTERN.fullmatch(cache_id) else None

        if valid_cache_id is None and inline_values is not None:
            try:
                inline_data = json.loads(inline_values)
            except json.JSONDecodeError as exc:
                inline_error = str(exc)
        elif valid_cache_id is None:
            inline_error = "missing data-ref or data-values"

        specs.append(
            {
                "match": m,
                "chart_type": chart_type,
                "cache_id": valid_cache_id,
                "inline_data": inline_data,
                "inline_error": inline_error,
            }
        )

    parts: list[str] = []
    last_end = 0
    for spec in specs:
        match = spec["match"]
        parts.append(output[last_end : match.start()])

        if spec.get("skip"):
            parts.append(match.group(0))
            last_end = match.end()
            continue

        chart_type = spec["chart_type"]
        cache_id = spec["cache_id"]

        if cache_id:
            data = data_by_id.get(cache_id)
        elif spec["inline_error"]:
            logger.warning(
                f"Magazine chart-slot data-values invalid for {chart_type}: {spec['inline_error']}",
                event="magazine.chart.render_failed",
                data={"chart_type": chart_type, "reason": "invalid_data_values"},
            )
            data = None
        else:
            data = spec["inline_data"]

        if data is None and cache_id:
            logger.warning(
                f"Magazine chart-slot cache miss for {cache_id}",
                event="magazine.chart.render_failed",
                data={"chart_type": chart_type, "cache_id": cache_id, "reason": "cache_miss"},
            )
            parts.append(_CHART_SLOT_PLACEHOLDER)
        elif data is None:
            parts.append(_CHART_SLOT_PLACEHOLDER)
        else:
            svg = render_chart(chart_type, data)
            parts.append(svg if svg is not None else _CHART_SLOT_PLACEHOLDER)

        last_end = match.end()
    parts.append(output[last_end:])
    return "".join(parts)


def _resolve_data_refs(output: str, data_by_id: Mapping[str, Any]) -> str:
    """Resolve data-ref="cr_..." attributes in magazine HTML to inline data-values.

    Best-effort: if a data-ref attribute is split across chunks, it passes
    through unresolved (graceful degradation — the chart renders without data).
    """
    matches = list(_MAGAZINE_DATA_REF_PATTERN.finditer(output))
    if not matches:
        return output

    results = [data_by_id.get(match.group(2)) for match in matches]

    for match, data in zip(reversed(matches), reversed(results), strict=True):
        if data is None:
            continue
        data_json = json_for_xml(data, attr=True)
        replacement = f"data-values='{data_json}'"
        output = output[: match.start()] + replacement + output[match.end() :]

    return output


async def resolve_magazine_payload(
    output: str,
    *,
    resolve_sources: Callable[[list[str]], Awaitable[Mapping[str, Any]]],
) -> str:
    """Resolve one magazine's chart and data sources through a single authorized batch."""
    if not output:
        return output
    cache_ids = [match.group(2) for match in _MAGAZINE_DATA_REF_PATTERN.finditer(output)]
    for match in _MAGAZINE_CHART_SLOT_PATTERN.finditer(output):
        cache_id = _parse_html_attrs(match.group("attrs")).get("data-ref")
        if cache_id is not None and RESULT_CACHE_ID_PATTERN.fullmatch(cache_id):
            cache_ids.append(cache_id)
    data_by_id = await resolve_sources(list(dict.fromkeys(cache_ids))) if cache_ids else {}
    output = _resolve_chart_slots(output, data_by_id)
    return _resolve_data_refs(output, data_by_id)
