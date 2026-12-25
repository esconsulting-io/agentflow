"""Forecast a cached time-series dataset with exponential smoothing (ETS / Holt-Winters).

The input is a view-bindable dataset already cached in this conversation (a ``cr_…`` id). The output is a new
declared dataset that a line ``chart`` binds by ``ref``: an ``actual`` series, a ``forecast`` series that starts
at the last actual row, and ``lo<level>`` / ``hi<level>`` prediction-interval columns per level. A ``note``
describes the model and its holdout accuracy, and the dataset endpoint shows it under the chart.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math
import re
from typing import Annotated, Any, Literal
import warnings

import numpy as np
from pydantic import Field

from agentflow_core import ToolRuntimeContext
from agentflow_core.artifacts.a2mdx_components import CHART_ROW_LIMIT
from agentflow_core.artifacts.forecast_views import (
    ACTUAL_COLUMN,
    DATE_COLUMN,
    FORECAST_COLUMN,
    GROUP_COLUMN,
    band_columns,
    forecast_report_chart,
    forecast_view_tag,
)
from agentflow_core.dataset_store import DatasetUnavailableError, resolve_dataset
from agentflow_core.datasets import parse_dataset
from agentflow_core.decorators import tool
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tools.datasets import profile_dataset
from agentflow_core.tools.result_summarizers import register_cached_tool

logger = get_logger()

TOOL_NAME = "forecast_timeseries"
MIN_HISTORY = 8
# ETS fitting is O(n); the most recent periods carry the signal and bound request latency.
MAX_FITTED_HISTORY = 2000
MAX_GROUPS = 8

Grain = Literal["hour", "day", "week", "month"]
_SEASON_LENGTH: dict[str, int] = {"hour": 24, "day": 7, "week": 52, "month": 12}
_SEASON_NAME: dict[str, str] = {"hour": "daily", "day": "weekly", "week": "yearly", "month": "yearly"}
_MONTH_LABEL = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_DATE_LABEL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME_LABEL = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?P<seconds>:[0-9]{2})?(?P<offset>Z|[+-][0-9]{2}:[0-9]{2})?"
)
LABEL_FORMS = "YYYY-MM months, YYYY-MM-DD dates, or YYYY-MM-DDTHH:MM[:SS] times with an optional Z or ±HH:MM offset"

CacheId = Annotated[str, Field(pattern=r"^cr_[a-f0-9]{12}$", description="cache_id of the dataset to forecast.")]
MAX_HORIZON = 104
Horizon = Annotated[
    int,
    Field(ge=1, description="Future periods to forecast: at most 104 and at most the number of history periods."),
]
Levels = Annotated[
    list[Annotated[int, Field(ge=50, le=99)]],
    Field(min_length=1, max_length=3, description="Prediction-interval levels in percent, 50-99."),
]


@dataclass(frozen=True, slots=True)
class _Axis:
    """Regularly spaced period labels; future labels are written in the same form as the history's."""

    grain: Grain
    labels: list[str]
    form: Literal["month", "date", "time"]
    # Time labels only: whether they carry seconds, and the offset suffix ("", "Z" or "±HH:MM") they end with.
    seconds: bool = False
    offset: str = ""

    def future(self, count: int) -> list[str]:
        last = self.labels[-1]
        if self.form == "month":
            year, month = (int(part) for part in last.split("-"))
            out = []
            for _ in range(count):
                month += 1
                if month == 13:
                    year, month = year + 1, 1
                out.append(f"{year:04d}-{month:02d}")
            return out
        step = {"hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1)}[self.grain]
        if self.form == "time":
            moment = datetime.fromisoformat(last).replace(tzinfo=None)
            timespec = "seconds" if self.seconds else "minutes"
            return [(moment + step * (i + 1)).isoformat(timespec=timespec) + self.offset for i in range(count)]
        day = date.fromisoformat(last)
        return [(day + step * (i + 1)).isoformat() for i in range(count)]


def _error(message: str, error_type: str) -> ToolError:
    return ToolError(message, tool_name=TOOL_NAME, is_retryable=False, error_type=error_type)


def _axis(labels: list[Any], date_key: str) -> _Axis:
    if not all(isinstance(label, str) for label in labels):
        raise _error(f"{date_key} must hold date strings", "ForecastInvalidDates")
    if len(set(labels)) != len(labels):
        raise _error(f"{date_key} values repeat; pass group_key for one series per group", "ForecastInvalidDates")
    if all(_MONTH_LABEL.fullmatch(label) for label in labels):
        months = [int(label[:4]) * 12 + int(label[5:7]) for label in labels]
        if any(b - a != 1 for a, b in zip(months, months[1:], strict=False)):
            raise _error(f"{date_key} is not regularly spaced by month", "ForecastIrregularSpacing")
        return _Axis("month", labels, "month")
    times = [match for match in (_TIME_LABEL.fullmatch(label) for label in labels) if match is not None]
    if all(_DATE_LABEL.fullmatch(label) for label in labels):
        form: Literal["date", "time"] = "date"
    elif len(times) == len(labels):
        if len({(match["seconds"] is None, match["offset"] is None) for match in times}) != 1:
            raise _error(
                f"{date_key} mixes time labels with and without seconds or a UTC offset; use one form throughout",
                "ForecastInvalidDates",
            )
        form = "time"
    else:
        invalid = [
            label
            for label in labels
            if not (_MONTH_LABEL.fullmatch(label) or _DATE_LABEL.fullmatch(label) or _TIME_LABEL.fullmatch(label))
        ]
        problem = f"value {invalid[0]!r} is not one of" if invalid else "mixes label forms; use exactly one of"
        raise _error(f"{date_key} {problem} {LABEL_FORMS}", "ForecastInvalidDates")
    try:
        moments = [datetime.fromisoformat(label) for label in labels]
    except ValueError as exc:
        raise _error(f"{date_key} holds an invalid date or time: {exc}", "ForecastInvalidDates") from exc
    steps = {b - a for a, b in zip(moments, moments[1:], strict=False)}
    grains: dict[timedelta, Grain] = {timedelta(hours=1): "hour", timedelta(days=1): "day", timedelta(weeks=1): "week"}
    if len(steps) != 1 or next(iter(steps)) not in grains:
        raise _error(
            f"{date_key} is not regularly spaced (found steps {sorted(str(step) for step in steps)}); forecasting "
            "needs one hourly, daily, weekly or monthly step with no gaps",
            "ForecastIrregularSpacing",
        )
    grain = grains[next(iter(steps))]
    if form == "date":
        return _Axis(grain, labels, "date")
    last = times[-1]
    return _Axis(grain, labels, "time", seconds=last["seconds"] is not None, offset=last["offset"] or "")


def _fit(values: np.ndarray, season: int | None, error: Literal["add", "mul"] = "add") -> Any:
    import pandas as pd  # noqa: PLC0415  # LAYER-1[optional-sdk]: load the statistical fitting backend only when fitting a forecast
    from statsmodels.tsa.exponential_smoothing.ets import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load the statistical fitting backend only when fitting a forecast
        ETSModel,
    )

    model = ETSModel(
        pd.Series(values),
        error=error,
        trend="add",
        damped_trend=True,
        seasonal="add" if season else None,
        seasonal_periods=season,
    )
    with warnings.catch_warnings():
        # Optimiser convergence chatter is not actionable for the caller; the holdout error reports quality.
        warnings.simplefilter("ignore")
        return model.fit(disp=False)


@dataclass(frozen=True, slots=True)
class _SeriesForecast:
    mean: list[float]
    intervals: dict[int, tuple[list[float], list[float]]]
    model: str
    mape: float | None
    fitted: int
    clipped: bool


def _fit_preferring_multiplicative(history: np.ndarray, season: int | None) -> tuple[Any, str]:
    """Multiplicative error keeps intervals proportional (and positive) for strictly positive series.

    A series with a zero or negative value, or whose multiplicative fit fails or yields non-finite
    parameters, is fitted with additive error; the returned label names the model actually used.
    """
    if not bool((history > 0).all()):
        return _fit(history, season, "add"), "additive error"
    try:
        fitted = _fit(history, season, "mul")
    except (ValueError, np.linalg.LinAlgError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    else:
        if bool(np.isfinite(fitted.params).all()):
            return fitted, "multiplicative error"
        reason = "non-finite parameters"
    logger.info(
        f"Multiplicative-error fit rejected ({reason}); fitting additive error",
        event="forecast.multiplicative_fit_rejected",
        data={"reason": reason, "points": len(history), "season": season},
    )
    return _fit(history, season, "add"), "additive error"


def _forecast_series(values: list[float], axis: _Axis, horizon: int, levels: list[int]) -> _SeriesForecast:
    history = np.asarray(values[-MAX_FITTED_HISTORY:], dtype=float)
    season_length = _SEASON_LENGTH[axis.grain]
    season = season_length if len(history) >= 2 * season_length else None
    fitted, error_kind = _fit_preferring_multiplicative(history, season)
    prediction = fitted.get_prediction(start=len(history), end=len(history) + horizon - 1)
    mean = [float(value) for value in prediction.predicted_mean]
    # A series that never goes negative must not get a negative bound (additive errors can produce one).
    non_negative = bool((history >= 0).all())
    clipped = False
    intervals: dict[int, tuple[list[float], list[float]]] = {}
    for level in levels:
        frame = prediction.summary_frame(alpha=1 - level / 100)
        lower = [float(v) for v in frame["pi_lower"]]
        if non_negative and any(v < 0 for v in lower):
            clipped = True
            lower = [max(v, 0.0) for v in lower]
        intervals[level] = (lower, [float(v) for v in frame["pi_upper"]])
    if non_negative:
        mean = [max(v, 0.0) for v in mean]
    holdout = max(1, min(horizon, int(0.2 * len(history))))
    mape: float | None = None
    if len(history) - holdout >= MIN_HISTORY:
        train = history[:-holdout]
        train_season = season if season and len(train) >= 2 * season else None
        predicted = np.asarray(_fit_preferring_multiplicative(train, train_season)[0].forecast(holdout), dtype=float)
        actual = history[-holdout:]
        nonzero = actual != 0
        if nonzero.any():
            mape = float(np.mean(np.abs((actual[nonzero] - predicted[nonzero]) / actual[nonzero])) * 100)
    model = (
        f"Holt-Winters ({error_kind}, additive {_SEASON_NAME[axis.grain]} seasonality)"
        if season
        else f"Holt's damped trend ({error_kind}; no seasonality: fewer than 2 full {_SEASON_NAME[axis.grain]} seasons)"
    )
    return _SeriesForecast(mean, intervals, model, mape, len(history), clipped)


def _short_model(model: str) -> str:
    return model.split(" (")[0]


def _rows_for(
    axis: _Axis,
    values: list[float],
    mean: list[float],
    intervals: dict[int, tuple[list[float], list[float]]],
    levels: list[int],
    group: dict[str, str],
    shown_history: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    labels, values = axis.labels[-shown_history:], values[-shown_history:]
    last = len(values) - 1
    for index, (label, value) in enumerate(zip(labels, values, strict=True)):
        # The forecast and its bands start at the last actual point so the line and bands connect.
        at_join = index == last
        row: dict[str, Any] = {
            DATE_COLUMN: label,
            **group,
            ACTUAL_COLUMN: value,
            FORECAST_COLUMN: value if at_join else None,
        }
        for level in levels:
            lower_key, upper_key = band_columns(level)
            row[lower_key] = value if at_join else None
            row[upper_key] = value if at_join else None
        rows.append(row)
    for step, label in enumerate(axis.future(len(mean))):
        # Cents precision; floor/ceil keep lower <= forecast <= upper and the nesting after rounding.
        row = {DATE_COLUMN: label, **group, ACTUAL_COLUMN: None, FORECAST_COLUMN: round(mean[step], 2)}
        for level in levels:
            lower, upper = intervals[level]
            lower_key, upper_key = band_columns(level)
            row[lower_key] = math.floor(min(lower[step], mean[step]) * 100) / 100
            row[upper_key] = math.ceil(max(upper[step], mean[step]) * 100) / 100
        rows.append(row)
    return rows


def _forecast(
    rows: list[dict[str, Any]],
    date_key: str,
    value_key: str,
    horizon: int,
    levels: list[int],
    group_key: str | None,
    partial_periods: frozenset[str] = frozenset(),
    currency: str | None = None,
) -> dict[str, Any]:
    """Forecast each group; boundary periods the source flags as partial are left out of the fit."""

    def partial(row: dict[str, Any]) -> bool:
        label = row.get(date_key)
        return isinstance(label, str) and label in partial_periods

    groups: dict[str | None, list[dict[str, Any]]] = {}
    excluded = sorted({row[date_key] for row in rows if partial(row)})
    for row in rows:
        if partial(row):
            continue
        key = row.get(group_key) if group_key is not None else None
        if group_key is not None and (not isinstance(key, str) or not key.strip()):
            raise _error(f"{group_key} values must be nonempty strings", "ForecastInvalidGroups")
        groups.setdefault(key, []).append(row)
    if len(groups) > MAX_GROUPS:
        raise _error(
            f"{group_key} has {len(groups)} groups; forecasting supports at most {MAX_GROUPS}", "ForecastTooManyGroups"
        )
    if not groups:
        raise _error(
            f"The dataset has no history rows to forecast{' outside its partial periods' if excluded else ''}; "
            f"provide at least {MIN_HISTORY} periods",
            "ForecastHistoryTooShort",
        )
    prepared: list[tuple[str | None, _Axis, list[float]]] = []
    for group, group_rows in groups.items():
        ordered = sorted(group_rows, key=lambda row: str(row.get(date_key)))
        axis = _axis([row.get(date_key) for row in ordered], date_key)
        values: list[float] = []
        for row in ordered:
            value = row.get(value_key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise _error(
                    f"{value_key} must be a finite number on every history row (no nulls)", "ForecastInvalidValues"
                )
            values.append(float(value))
        if len(values) < MIN_HISTORY:
            raise _error(
                f"{len(values)} periods of history{f' for {group}' if group is not None else ''} is too short to "
                f"forecast; provide at least {MIN_HISTORY}",
                "ForecastHistoryTooShort",
            )
        prepared.append((group, axis, values))
    shortest = min(len(values) for _, _, values in prepared)
    limit = min(MAX_HORIZON, shortest)
    if horizon > limit:
        grain = prepared[0][1].grain
        raise _error(
            f"horizon {horizon} exceeds the limit of {limit} {grain}s. A forecast may extend at most as many "
            f"periods as the history it is fitted on ({shortest} {grain}s here) and never more than {MAX_HORIZON}. "
            f"Choose a horizon of {limit} or fewer, or tell the user the longest forecast this history supports.",
            "ForecastHorizonTooLong",
        )
    # A band chart draws every row (bands have no density view), so each group keeps only the most recent
    # history that fits the chart row limit beside its forecast; the model is still fitted on full history.
    shown_history = CHART_ROW_LIMIT // len(prepared) - horizon
    output: list[dict[str, Any]] = []
    models: list[str] = []
    mapes: list[float] = []
    fitted_counts: list[int] = []
    clipped = False
    for group, axis, values in prepared:
        result = _forecast_series(values, axis, horizon, levels)
        output.extend(
            _rows_for(
                axis,
                values,
                result.mean,
                result.intervals,
                levels,
                {GROUP_COLUMN: group} if group is not None else {},
                shown_history,
            )
        )
        models.append(result.model)
        fitted_counts.append(result.fitted)
        clipped = clipped or result.clipped
        if result.mape is not None:
            mapes.append(result.mape)
    grain = prepared[0][1].grain
    if group_key is None:
        accuracy = f"holdout MAPE {mapes[0]:.1f}%" if mapes else "holdout MAPE unavailable (history too short)"
        summary = f"{models[0]} fitted on {fitted_counts[0]} {grain}s; {accuracy}"
    else:
        names = "/".join(dict.fromkeys(_short_model(model) for model in models))
        history = (
            f"{fitted_counts[0]} {grain}s"
            if len(set(fitted_counts)) == 1
            else f"{min(fitted_counts)}–{max(fitted_counts)} {grain}s"
        )
        accuracy = (
            f"holdout MAPE {min(mapes):.1f}–{max(mapes):.1f}%"
            if len(mapes) > 1
            else (f"holdout MAPE {mapes[0]:.1f}%" if mapes else "holdout MAPE unavailable")
        )
        summary = f"{names} per {group_key} ({len(models)} models), {history}; {accuracy}"
    level_text = "/".join(f"{level}%" for level in levels)
    columns: list[dict[str, Any]] = [{"name": DATE_COLUMN, "type_family": "temporal"}]
    if group_key is not None:
        columns.append({"name": GROUP_COLUMN, "type_family": "string"})
    # The forecast is in the source column's units; carry its declared currency to every value column.
    money = {"currency": currency} if currency else {}
    value_names = [ACTUAL_COLUMN, FORECAST_COLUMN, *(name for level in levels for name in band_columns(level))]
    columns += [{"name": name, "type_family": "numeric", **money} for name in value_names]
    exclusion = f"; partial periods {', '.join(excluded)} excluded" if excluded else ""
    if clipped:
        floor = "$0" if currency == "USD" else (f"0 {currency}" if currency else "0")
        exclusion += f"; lower bounds clipped at {floor}"
    if any(len(values) > shown_history for _, _, values in prepared):
        exclusion += f"; chart shows the last {shown_history} {grain}s of history"
    return {
        "rows": output,
        "columns": columns,
        "horizon": horizon,
        "levels": levels,
        "note": f"{summary}; {level_text} intervals{exclusion}",
    }


@tool(
    name=TOOL_NAME,
    label="Forecast Time Series",
    description=(
        "Forecast a cached time-series dataset (a cr_ id from this conversation) with exponential smoothing. "
        "Fit on all available history up to the end of the source's available_range, and at least 2 full "
        "seasons when they exist (re-query the source tool for its full range first), unless the user asks for "
        "a specific window. Strictly positive series use multiplicative errors so intervals stay positive; "
        "otherwise lower bounds are clipped at 0 for non-negative series and the note says so. "
        "The grain is inferred from regular date spacing (hour, day, week or month). "
        "horizon may be at most 104 periods and at most the number of history periods; "
        "a longer request is rejected so you can explain or choose a valid horizon. "
        "The result's summary includes view_tag: show that line chart as-is, adjusting only title and formatting."
    ),
    tags=["forecast", "timeseries", "statistics", "dataset"],
    group="Data Processing",
    icon="presentation_chart_bar",
    cache="always",
)
async def forecast_timeseries(
    dataset: CacheId,
    date_key: str,
    value_key: str,
    horizon: Horizon,
    levels: Levels | None = None,
    group_key: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Forecast one numeric column of a cached dataset over its date column.

    Args:
        dataset: cache_id (cr_...) of a dataset from this conversation.
        date_key: Column holding the regularly spaced period labels (ISO dates/times or YYYY-MM).
        value_key: Numeric column to forecast.
        horizon: Future periods to forecast: at most 104 and at most the number of history periods.
        levels: Prediction-interval levels in percent (default [80, 95]; each 50-99).
        group_key: Optional string column splitting the rows into at most 8 series, forecast separately.
    """
    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise _error("forecast_timeseries needs a conversation", "ForecastNoConversation")
    try:
        resolved = await resolve_dataset(conversation_id, dataset)
    except DatasetUnavailableError as exc:
        raise _error(str(exc), "ForecastDatasetUnavailable") from exc
    if resolved is None:
        raise _error(f"{dataset} is not a cached dataset issued in this conversation", "ForecastDatasetNotFound")
    names = set(resolved.dataset.column_names)
    for key in (date_key, value_key, *([group_key] if group_key is not None else [])):
        if key not in names:
            raise _error(f"Unknown column {key!r}; dataset columns are {sorted(names)}", "ForecastUnknownColumn")
    chosen_levels = sorted(set(levels if levels is not None else [80, 95]))
    partial = (
        frozenset(resolved.partial_periods.values)
        if resolved.partial_periods is not None and resolved.partial_periods.column == date_key
        else frozenset()
    )
    value_column = next(column for column in resolved.dataset.columns if column.name == value_key)
    return await asyncio.to_thread(
        _forecast,
        resolved.dataset.rows,
        date_key,
        value_key,
        horizon,
        chosen_levels,
        group_key,
        partial,
        value_column.currency,
    )


def _summarize_forecast(result: dict[str, Any]) -> dict[str, Any]:
    summary = {
        **profile_dataset(parse_dataset(result, items_key="rows", columns_key="columns")),
        "note": result["note"],
    }
    by_name = {column["name"]: column for column in result["columns"]}
    grouped = GROUP_COLUMN in by_name
    currency = by_name[FORECAST_COLUMN].get("currency")
    summary["view_tag"] = forecast_view_tag(result["levels"], grouped=grouped, currency=currency)
    summary["report_chart"] = forecast_report_chart(result["levels"], grouped=grouped, currency=currency)
    summary["view_instructions"] = (
        "Show view_tag as-is in chat, or report_chart as a report chart block; adjust only title and formatting."
    )
    return summary


register_cached_tool(
    tool_name=TOOL_NAME,
    summarizer=_summarize_forecast,
    items_key="rows",
    dataset_columns_key="columns",
    dataset_note_key="note",
    dataset_forecast_levels_key="levels",
)
