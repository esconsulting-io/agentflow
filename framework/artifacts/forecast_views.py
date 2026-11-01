"""The view contract for forecast datasets, shared by forecast_timeseries and the view validator.

A forecast dataset has ``date``, ``actual`` and ``forecast`` columns plus one ``lo<level>`` / ``hi<level>``
pair per interval level. A ``line_chart`` that binds one must draw the actual and forecast series with
their roles and one band per level; anything else would show interval bounds as ordinary lines.
"""

from __future__ import annotations

import json
from typing import Any

from framework.tools.result_summarizers import CACHE_ID_TOKEN

DATE_COLUMN = "date"
ACTUAL_COLUMN = "actual"
FORECAST_COLUMN = "forecast"
GROUP_COLUMN = "group"


def band_columns(level: int) -> tuple[str, str]:
    return f"lo{level}", f"hi{level}"


def required_series() -> list[dict[str, str]]:
    return [
        {"key": ACTUAL_COLUMN, "label": "Actual", "role": "actual"},
        {"key": FORECAST_COLUMN, "label": "Forecast", "role": "forecast"},
    ]


def required_bands(levels: list[int]) -> list[dict[str, str]]:
    return [
        {
            "for": FORECAST_COLUMN,
            "lower": band_columns(level)[0],
            "upper": band_columns(level)[1],
            "label": f"{level}% interval",
        }
        for level in levels
    ]


def forecast_report_chart(
    levels: list[int], *, grouped: bool, currency: str | None, cache_id: str = CACHE_ID_TOKEN
) -> dict[str, Any]:
    """The forecast view as a report ``chart`` block: the same fields as the chat tag, as JSON values."""
    return {
        "type": "line",
        "ref": cache_id,
        "title": "Forecast",
        "label_key": DATE_COLUMN,
        **({"group_key": GROUP_COLUMN} if grouped else {}),
        **({"value_format": "currency", "currency": currency} if currency else {}),
        "series": required_series(),
        "bands": required_bands(levels),
    }


def forecast_view_tag(levels: list[int], *, grouped: bool, currency: str | None, cache_id: str = CACHE_ID_TOKEN) -> str:
    """A ready-to-use line_chart tag for a forecast dataset (one forecast per group when grouped)."""
    chart = forecast_report_chart(levels, grouped=grouped, currency=currency, cache_id=cache_id)
    series = json.dumps(chart["series"], separators=(",", ":"))
    bands = json.dumps(chart["bands"], separators=(",", ":"))
    group = f' group_key="{GROUP_COLUMN}"' if grouped else ""
    money = f' value_format="currency" currency="{currency}"' if currency else ""
    return (
        f'<line_chart ref="{cache_id}" title="Forecast" label_key="{DATE_COLUMN}"{group}{money} '
        f"series='{series}' bands='{bands}' />"
    )


def forecast_view_issue(levels: list[int], spec: dict[str, Any], *, grouped: bool, currency: str | None) -> str | None:
    """Why a line_chart spec over a forecast dataset does not draw it as a forecast, or None when it does."""
    raw_series = spec.get("series")
    series = raw_series if isinstance(raw_series, list) else []
    # Only well-typed entries are compared here; the component contracts reject malformed ones.
    roles = {
        item["key"]: item.get("role") for item in series if isinstance(item, dict) and isinstance(item.get("key"), str)
    }
    raw_bands = spec.get("bands")
    bands = raw_bands if isinstance(raw_bands, list) else []
    drawn = {
        (band["for"], band["lower"], band["upper"])
        for band in bands
        if isinstance(band, dict) and all(isinstance(band.get(key), str) for key in ("for", "lower", "upper"))
    }
    missing: list[str] = []
    if grouped and spec.get("group_key") != GROUP_COLUMN:
        missing.append(f'group_key="{GROUP_COLUMN}" so each group gets its own forecast')
    if roles.get(ACTUAL_COLUMN) != "actual":
        missing.append(f'the "{ACTUAL_COLUMN}" series with role "actual"')
    if roles.get(FORECAST_COLUMN) != "forecast":
        missing.append(f'the "{FORECAST_COLUMN}" series with role "forecast"')
    for level in levels:
        lower, upper = band_columns(level)
        if (FORECAST_COLUMN, lower, upper) not in drawn:
            missing.append(
                f'a band for "{FORECAST_COLUMN}" with lower "{lower}" and upper "{upper}" ({level}% interval)'
            )
    bound_as_lines = sorted(key for key in roles if key not in {ACTUAL_COLUMN, FORECAST_COLUMN})
    if bound_as_lines:
        missing.append(f"no interval columns as plain series (remove {', '.join(bound_as_lines)} from series)")
    if not missing:
        return None
    return (
        "This dataset is a forecast. Draw it with "
        + "; ".join(missing)
        + f". Use exactly: {forecast_view_tag(levels, grouped=grouped, currency=currency, cache_id='<this cache_id>')}"
    )


__all__ = [
    "ACTUAL_COLUMN",
    "CACHE_ID_TOKEN",
    "DATE_COLUMN",
    "FORECAST_COLUMN",
    "GROUP_COLUMN",
    "band_columns",
    "forecast_report_chart",
    "forecast_view_issue",
    "forecast_view_tag",
    "required_bands",
    "required_series",
]
