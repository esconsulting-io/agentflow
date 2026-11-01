"""Deterministic synthetic sales datasets for data-bound view verification.

Registered only when ``AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED=true`` (refused
in production-like environments). Daily revenue for five regions over two
years is a pure function of (region, day), so ``sales_fixture_manifest`` states
the exact totals, peaks and per-region sums a live run must reproduce. Region
names deliberately contain punctuation, markup, emoji and CJK text.
``query_sales_warehouse`` returns per-region aggregates in the warehouse SQL result
shape, with the ``Decimal`` values Snowflake's DictCursor returns for scaled NUMBER columns.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from datetime import date, timedelta
from decimal import Decimal
import math
import random
from typing import Any, Literal

from config.settings import AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED, AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.registry import tool_registry
from framework.tools.datasets import DatasetPeriods
from framework.tools.progress import ToolProgress
from framework.tools.result_summarizers import dataset_profile_summarizer, register_cached_tool

REGIONS: tuple[str, ...] = (
    "North & Co",
    'O\'Brien, "East"',
    "<script>alert(1)</script>",
    "South 🚀 </table>",
    "東京 West",
)
FIXTURE_START = date(2024, 1, 1)
FIXTURE_END = date(2025, 12, 31)
_SEED = 20261024
_BASE = (1200, 950, 700, 1500, 1100)
_WEEKDAY_LIFT = (0, 50, 80, 60, 120, 200, -150)

Grain = Literal["hour", "day", "week", "month", "total"]
GroupBy = Literal["none", "region", "region_columns"]
TIMESERIES_TOOL_NAME = "get_sales_timeseries"
ORDERS_TOOL_NAME = "get_sales_orders"
WAREHOUSE_TOOL_NAME = "query_sales_warehouse"
SALES_FIXTURE_TOOL_NAMES = frozenset({TIMESERIES_TOOL_NAME, ORDERS_TOOL_NAME, WAREHOUSE_TOOL_NAME})
SALES_PERIODS = DatasetPeriods(
    column="period",
    start_key="start",
    end_key="end",
    partial_periods_key="partial_periods",
    requested_start_key="requested_start",
    requested_end_key="requested_end",
    available_start_key="available_start",
    available_end_key="available_end",
)


def _days() -> list[date]:
    return [FIXTURE_START + timedelta(days=offset) for offset in range((FIXTURE_END - FIXTURE_START).days + 1)]


def _daily_revenue(region_index: int, day: date) -> int:
    offset = (day - FIXTURE_START).days
    seasonal = round(300 * math.sin(2 * math.pi * offset / 365.25 + region_index))
    noise = random.Random(_SEED + region_index * 100_000 + offset).randint(-100, 100)
    return _BASE[region_index] + seasonal + _WEEKDAY_LIFT[day.weekday()] + (offset // 7) * (region_index + 1) + noise


def _daily_orders(region_index: int, day: date) -> list[int]:
    """Split one region-day's revenue into deterministic order amounts that sum to it exactly."""
    offset = (day - FIXTURE_START).days
    count = 4 + (offset + region_index) % 4
    revenue = _daily_revenue(region_index, day)
    rng = random.Random(_SEED * 7 + region_index * 100_000 + offset)
    cuts = sorted(rng.sample(range(1, revenue), count - 1))
    bounds = [0, *cuts, revenue]
    return [bounds[i + 1] - bounds[i] for i in range(count)]


# Hourly behaviour. Each region-day total is redistributed across its 24 hours, so every coarser grain keeps
# its exact totals; only the within-day shape is synthetic. Regions trade in different time zones, so their
# business-hours peaks are offset; weekends are flatter with a later, smaller peak.
_REGION_HOUR_OFFSET = (0, 1, 3, -2, 8)
# (date, hour) -> weight multiplier: incident spikes and one short outage, applied to every region.
HOURLY_SPIKES: tuple[tuple[date, int], ...] = (
    (date(2024, 3, 14), 14),
    (date(2024, 7, 4), 19),
    (date(2024, 11, 29), 10),
    (date(2025, 2, 11), 9),
    (date(2025, 9, 22), 15),
)
HOURLY_OUTAGE: tuple[date, tuple[int, ...]] = (date(2025, 6, 3), (13, 14, 15))
_SPIKE_MULTIPLIER = 7.0
_OUTAGE_MULTIPLIER = 0.01


def _hour_weights(region_index: int, day: date) -> list[float]:
    rng = random.Random(_SEED * 13 + region_index * 100_000 + (day - FIXTURE_START).days)
    weekend = day.weekday() >= 5
    weights = []
    for hour in range(24):
        local = (hour + _REGION_HOUR_OFFSET[region_index]) % 24
        if weekend:
            shape = 0.2 + 0.6 * math.exp(-(((local - 14) / 4.0) ** 2)) + 0.3 * math.exp(-(((local - 20) / 2.0) ** 2))
        else:
            shape = (
                0.08
                + math.exp(-(((local - 11) / 2.6) ** 2))
                + 0.75 * math.exp(-(((local - 16) / 2.4) ** 2))
                + 0.2 * math.exp(-(((local - 20) / 1.8) ** 2))
            )
        weight = shape * (0.9 + 0.2 * rng.random())
        if (day, hour) in HOURLY_SPIKES:
            weight *= _SPIKE_MULTIPLIER
        if day == HOURLY_OUTAGE[0] and hour in HOURLY_OUTAGE[1]:
            weight *= _OUTAGE_MULTIPLIER
        weights.append(weight)
    return weights


def _split_by_hour(total: int, region_index: int, day: date) -> list[int]:
    """Split one region-day amount into 24 deterministic hourly parts that sum to it exactly."""
    weights = _hour_weights(region_index, day)
    scale = total / sum(weights)
    parts = [int(weight * scale) for weight in weights]
    remainders = sorted(range(24), key=lambda hour: weights[hour] * scale - parts[hour], reverse=True)
    for hour in remainders[: total - sum(parts)]:
        parts[hour] += 1
    return parts


def _period(day: date, grain: Grain, start: date, end: date) -> str:
    if grain == "day":
        return day.isoformat()
    if grain == "week":
        return (day - timedelta(days=day.weekday())).isoformat()
    if grain == "month":
        return day.strftime("%Y-%m")
    return f"{start.isoformat()}/{end.isoformat()}"


def _parse_range(start: str, end: str) -> tuple[date, date]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError as exc:
        raise ToolError(f"start and end must be YYYY-MM-DD dates: {exc}", tool_name=TIMESERIES_TOOL_NAME) from exc
    if not FIXTURE_START <= first <= last <= FIXTURE_END:
        raise ToolError(
            f"Dates must satisfy {FIXTURE_START} <= start <= end <= {FIXTURE_END}.", tool_name=TIMESERIES_TOOL_NAME
        )
    return first, last


def _column(name: str, family: str, *, monetary: bool) -> dict[str, str]:
    """Revenue is in US dollars; the fixture declares it so views and forecasts format it as currency."""
    return {"name": name, "type_family": family, **({"currency": "USD"} if monetary else {})}


def _period_bounds(day: date, grain: Grain) -> tuple[date, date]:
    """First and last calendar day of the ``grain`` period containing ``day``."""
    if grain == "week":
        monday = day - timedelta(days=day.weekday())
        return monday, monday + timedelta(days=6)
    if grain == "month":
        following = date(day.year + day.month // 12, day.month % 12 + 1, 1)
        return day.replace(day=1), following - timedelta(days=1)
    return day, day


def sales_timeseries(grain: Grain, start: str, end: str, group_by: GroupBy, edge_cases: bool) -> dict[str, Any]:
    # The requested range is honoured exactly: boundary buckets are clipped to it and reported as partial.
    first, last = _parse_range(start, end)
    revenue: dict[tuple[str, int], int] = defaultdict(int)
    orders: dict[tuple[str, int], int] = defaultdict(int)
    periods: list[str] = []
    for day in _days():
        if not first <= day <= last:
            continue
        if grain == "hour":
            hours = [f"{day.isoformat()}T{hour:02d}:00" for hour in range(24)]
            periods.extend(hours)
            for region_index in range(len(REGIONS)):
                hourly_revenue = _split_by_hour(_daily_revenue(region_index, day), region_index, day)
                hourly_orders = _split_by_hour(len(_daily_orders(region_index, day)), region_index, day)
                for hour, period in enumerate(hours):
                    revenue[(period, region_index)] += hourly_revenue[hour]
                    orders[(period, region_index)] += hourly_orders[hour]
            continue
        period = _period(day, grain, first, last)
        if not periods or periods[-1] != period:
            periods.append(period)
        for region_index in range(len(REGIONS)):
            revenue[(period, region_index)] += _daily_revenue(region_index, day)
            orders[(period, region_index)] += len(_daily_orders(region_index, day))
    period_family = "string" if grain == "total" else "temporal"
    if group_by == "none":
        rows: list[dict[str, Any]] = [
            {
                "period": period,
                "revenue": sum(revenue[(period, r)] for r in range(len(REGIONS))),
                "orders": sum(orders[(period, r)] for r in range(len(REGIONS))),
            }
            for period in periods
        ]
        columns = [("period", period_family), ("revenue", "numeric"), ("orders", "numeric")]
        monetary = {"revenue"}
    elif group_by == "region":
        rows = [
            {"period": period, "region": name, "revenue": revenue[(period, r)], "orders": orders[(period, r)]}
            for period in periods
            for r, name in enumerate(REGIONS)
        ]
        columns = [("period", period_family), ("region", "string"), ("revenue", "numeric"), ("orders", "numeric")]
        monetary = {"revenue"}
    else:
        rows = [
            {"period": period, **{name: revenue[(period, r)] for r, name in enumerate(REGIONS)}} for period in periods
        ]
        columns = [("period", period_family), *((name, "numeric") for name in REGIONS)]
        monetary = set(REGIONS)
    if edge_cases:
        # Nulls and negatives on fixed positions; never zero-filled.
        for index, row in enumerate(rows):
            numeric_keys = [name for name, family in columns if family == "numeric"]
            if index % 37 == 5:
                row[numeric_keys[0]] = None
            elif index % 53 == 7:
                row[numeric_keys[0]] = -abs(row[numeric_keys[0]])
    # Boundary periods cut by the requested range (or the edge of the data) are partial; report them.
    partial_periods = [
        period
        for period, bounds in ((_period(day, grain, first, last), _period_bounds(day, grain)) for day in (first, last))
        if grain in ("week", "month") and (bounds[0] < first or bounds[1] > last)
    ]
    return {
        "rows": rows,
        "columns": [_column(name, family, monetary=name in monetary) for name, family in columns],
        "grain": grain,
        "group_by": group_by,
        "start": first.isoformat(),
        "end": last.isoformat(),
        "requested_start": start,
        "requested_end": end,
        "available_start": FIXTURE_START.isoformat(),
        "available_end": FIXTURE_END.isoformat(),
        "partial_periods": sorted(set(partial_periods)),
    }


def sales_orders(start: str, end: str) -> dict[str, Any]:
    first, last = _parse_range(start, end)
    rows: list[dict[str, Any]] = []
    sequence = 0
    for day in _days():
        for region_index, name in enumerate(REGIONS):
            for amount in _daily_orders(region_index, day):
                sequence += 1
                if first <= day <= last:
                    rows.append(
                        {
                            "order_id": f"SO-{sequence:06d}",
                            "date": day.isoformat(),
                            "region": name,
                            "revenue": amount,
                            "units": 1 + amount % 9,
                        }
                    )
    monetary = {"revenue"}
    columns = [
        ("order_id", "string"),
        ("date", "temporal"),
        ("region", "string"),
        ("revenue", "numeric"),
        ("units", "numeric"),
    ]
    return {
        "rows": rows,
        "columns": [_column(name, family, monetary=name in monetary) for name, family in columns],
        "start": first.isoformat(),
        "end": last.isoformat(),
    }


def _hourly_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    top = max(rows, key=lambda row: row["revenue"])
    return {
        "row_count": len(rows),
        "total_revenue": sum(row["revenue"] for row in rows),
        "peak_hour": {"period": top["period"], "revenue": top["revenue"]},
    }


def _warehouse_column(name: str, warehouse_type: str, family: str, scale: int | None) -> dict[str, Any]:
    return {
        "name": name,
        "type": warehouse_type,
        "type_family": family,
        "nullable": True,
        "precision": None if scale is None else 38,
        "scale": scale,
    }


def sales_warehouse_summary(start: str, end: str) -> dict[str, Any]:
    """Revenue, average order value and order count per region, as a Snowflake SQL result.

    ``revenue`` is NUMBER(38,2) and ``avg_order_value`` NUMBER(38,6), so the driver returns
    ``Decimal`` for both (AVG is rarely integral); ``orders`` is NUMBER(38,0) and arrives as ``int``.
    """
    revenue_by_region: dict[str, list[int]] = defaultdict(list)
    for order in sales_orders(start, end)["rows"]:
        revenue_by_region[order["region"]].append(order["revenue"])
    records = [
        {
            "region": region,
            "revenue": Decimal(sum(amounts)).quantize(Decimal("0.01")),
            "avg_order_value": (Decimal(sum(amounts)) / Decimal(len(amounts))).quantize(Decimal("0.000001")),
            "orders": len(amounts),
        }
        for region, amounts in revenue_by_region.items()
    ]
    columns = [
        _warehouse_column("region", "TEXT", "string", None),
        _warehouse_column("revenue", "FIXED", "numeric", 2),
        _warehouse_column("avg_order_value", "FIXED", "numeric", 6),
        _warehouse_column("orders", "FIXED", "numeric", 0),
    ]
    return {
        "records": records,
        "fields": [column["name"] for column in columns],
        "columns": columns,
        "total": len(records),
        "truncated": False,
        "effective_limit": None,
        "sql_executed": (
            "SELECT region, SUM(revenue) AS revenue, AVG(revenue) AS avg_order_value, COUNT(*) AS orders "
            "FROM sales.orders WHERE order_date BETWEEN %(start)s AND %(end)s GROUP BY region"
        ),
        "validation_issues": [],
        "query_id": "fixture-query",
        "dialect": "snowflake",
    }


def sales_fixture_manifest() -> dict[str, Any]:
    """Exact expected answers for live verification, computed from the same generator."""
    full = (FIXTURE_START.isoformat(), FIXTURE_END.isoformat())
    daily = sales_timeseries("day", *full, "none", False)["rows"]
    weekly = sales_timeseries("week", *full, "none", False)["rows"]
    monthly = sales_timeseries("month", *full, "none", False)["rows"]
    by_region = sales_timeseries("total", *full, "region", False)["rows"]
    orders = sales_orders(*full)["rows"]

    def peak(rows: list[dict[str, Any]]) -> dict[str, Any]:
        top = max(rows, key=lambda row: row["revenue"])
        return {"period": top["period"], "revenue": top["revenue"]}

    yearly: dict[str, int] = defaultdict(int)
    for row in daily:
        yearly[row["period"][:4]] += row["revenue"]
    return {
        "range": {"start": full[0], "end": full[1]},
        "regions": list(REGIONS),
        "total_revenue": sum(row["revenue"] for row in daily),
        "total_orders": len(orders),
        "revenue_by_year": dict(yearly),
        "revenue_by_region": {row["region"]: row["revenue"] for row in by_region},
        "revenue_by_month": {row["period"]: row["revenue"] for row in monthly},
        "weekly_revenue": {row["period"]: row["revenue"] for row in weekly},
        "peak_day": peak(daily),
        "peak_week": peak(weekly),
        "peak_month": peak(monthly),
        "weekly_partial_periods": sales_timeseries("week", *full, "none", False)["partial_periods"],
        "hourly_2025_q1": _hourly_summary(sales_timeseries("hour", "2025-01-01", "2025-03-31", "none", False)["rows"]),
        "hourly_spikes": [f"{day.isoformat()}T{hour:02d}:00" for day, hour in HOURLY_SPIKES],
        "hourly_outage": [f"{HOURLY_OUTAGE[0].isoformat()}T{hour:02d}:00" for hour in HOURLY_OUTAGE[1]],
        "row_counts": {
            "day": len(daily),
            "day_by_region": len(daily) * len(REGIONS),
            "hour": len(daily) * 24,
            "week": len(weekly),
            "month": len(monthly),
            "orders": len(orders),
        },
    }


async def get_sales_timeseries(
    grain: Grain,
    start: str,
    end: str,
    group_by: GroupBy = "none",
    edge_cases: bool = False,
) -> dict[str, Any]:
    """Return synthetic sales revenue and order counts aggregated by time grain.

    Data covers 2024-01-01 through 2025-12-31 for five regions. Aggregate here, not in the view:
    pick the grain and grouping the chart needs. The range is honoured exactly: week and month buckets at
    either end are clipped to it and listed in partial_periods.

    Args:
        grain: Time bucket: hour (YYYY-MM-DDTHH:00), day, week (labelled by its Monday), month (YYYY-MM), or total.
        start: First date to include, YYYY-MM-DD.
        end: Last date to include, YYYY-MM-DD.
        group_by: none for all regions combined; region for one row per period and region; region_columns
            for one numeric column per region (use for multi-series or stacked charts).
        edge_cases: Inject null and negative revenue values for edge-case testing.
    """
    return sales_timeseries(grain, start, end, group_by, edge_cases)


async def get_sales_orders(start: str, end: str) -> dict[str, Any]:
    """Return every synthetic sales order (order_id, date, region, revenue, units) in a date range.

    Args:
        start: First order date to include, YYYY-MM-DD.
        end: Last order date to include, YYYY-MM-DD.
    """
    return sales_orders(start, end)


async def query_sales_warehouse(start: str, end: str) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    """Return revenue, average order value and order count per region from the synthetic sales warehouse.

    Args:
        start: First order date to include, YYYY-MM-DD.
        end: Last order date to include, YYYY-MM-DD.
    """
    yield ToolProgress(phase="executing", status="Executing warehouse query")
    yield sales_warehouse_summary(start, end)


def register_sales_fixture_tools() -> None:
    """Register both fixture tools as cached, view-bindable datasets."""
    if tool_registry.get_tool(TIMESERIES_TOOL_NAME) is not None:
        return
    _register_fixture_tool(get_sales_timeseries, "Get Sales Timeseries", periods=SALES_PERIODS)
    _register_fixture_tool(get_sales_orders, "Get Sales Orders", periods=None)
    tool(
        name=WAREHOUSE_TOOL_NAME,
        label="Query Sales Warehouse",
        icon="presentation_chart_bar",
        tags=["fixture", "sales", "dataset"],
        group="Development Fixtures",
        cache="always",
    )(query_sales_warehouse)
    # Declared exactly as the warehouse SQL tool's result: rows under records, the tool's own truncation flag.
    register_cached_tool(
        tool_name=WAREHOUSE_TOOL_NAME,
        summarizer=dataset_profile_summarizer(items_key="records", columns_key="columns"),
        ttl_seconds=AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS,
        items_key="records",
        dataset_columns_key="columns",
        dataset_truncated_key="truncated",
    )


def _register_fixture_tool(func: Callable[..., Any], label: str, *, periods: DatasetPeriods | None) -> None:
    tool(
        name=func.__name__,
        label=label,
        icon="presentation_chart_bar",
        tags=["fixture", "sales", "dataset"],
        group="Development Fixtures",
        cache="always",
    )(func)
    register_cached_tool(
        tool_name=func.__name__,
        summarizer=dataset_profile_summarizer(items_key="rows", columns_key="columns", periods=periods),
        ttl_seconds=AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS,
        items_key="rows",
        dataset_columns_key="columns",
        dataset_periods=periods,
    )


if AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED:
    register_sales_fixture_tools()
