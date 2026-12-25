"""SQL statements of the admin usage reports.

The usage endpoints compose report sections from these builders and run them through ``fetch_report_rows``, so the
endpoint module never imports SQLAlchemy (LAYER-2).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, TypeAlias

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from agentflow_core.billing.usage_rows import USAGE_ROWS_CTE
from agentflow_core.billing.usage_summary import reporting_windows_cte

ReportQuery: TypeAlias = TextClause
"""A built usage report statement, with bind parameters still to supply."""

USAGE_ENTITY_TREND_LIMIT = 5


def report_query(sql: str) -> ReportQuery:
    """A report statement from literal SQL whose values are bound parameters."""
    return text(sql)


async def fetch_report_rows(
    session: AsyncSession, statement: ReportQuery, params: Mapping[str, Any], mode: Literal["one", "all"]
) -> Any:
    """Run one report statement: its single row mapping (``one``) or every row mapping (``all``)."""
    rows = (await session.execute(statement, params)).mappings()
    return rows.one() if mode == "one" else rows.all()


def usage_rows_query(sql: str) -> ReportQuery:
    return text(f"{USAGE_ROWS_CTE}\n{sql}")  # allow[QRY-5/formatted-sql:sql-builder]: callers pass in-code SQL


def usage_summary_query(queries: Mapping[str, str], *, scope_sql: str = "") -> ReportQuery:
    """One snapshot: daily/hourly buckets plus a bounded canonical ledger tail."""
    windows = reporting_windows_cte(scope_sql=scope_sql)
    dimensions = {
        "totals": "total",
        "by_day": "total",
        "by_day_model": "model",
        "by_model": "model",
        "by_user": "user",
        "by_agent": "agent",
        "monthly_spend": "total",
        "monthly_user_spend": "user",
        "comparison": "model",
    }
    sections = ["(SELECT ready FROM coverage) AS ready"]
    for name, query in queries.items():
        dimension = dimensions[name]
        since = ":earliest" if name == "comparison" else (":month_since" if name.startswith("monthly_") else ":since")
        scoped = f"""WITH usage_rows AS (
            SELECT * FROM reporting_rows WHERE dimension = '{dimension}' AND created_at >= {since}
        ) {query}"""  # noqa: S608  # QRY-5[sql-builder]: dimension/since come from the fixed `dimensions` map and literal bind names in this loop
        sections.append(f"(SELECT COALESCE(json_agg(section), '[]'::json)::text FROM ({scoped}) section) AS {name}")  # noqa: S608  # QRY-5[sql-builder]: section alias `name` is a key of the caller's fixed `queries` map
    # allow[QRY-5/formatted-sql:sql-builder]: in-code windows CTE + sections keyed by the fixed `dimensions` map
    return text(windows + "SELECT " + ", ".join(sections))


def usage_entity_query(
    with_sql: str,
    rollup_sql: str,
    *,
    source: str,
    history_filter: str,
    timestamp: str,
    identities: Mapping[str, str],
    volume: str,
) -> ReportQuery:
    """Read sparse counts from the same scoped events without materializing detailed rows."""
    keys = ", ".join(identities)
    order = f"{volume} DESC, {keys}"
    selected_keys = ", ".join(f"leader.{key}" for key in identities)
    source_match = " AND ".join(f"{column} = leader.{key}" for key, column in identities.items())
    return text(
        f"""
        {with_sql},
        entity_rollup AS MATERIALIZED (
            {rollup_sql}
            ORDER BY {order}
            LIMIT :top_limit
        ),
        trend_entities AS (
            SELECT {keys}
            FROM entity_rollup
            ORDER BY {order}
            LIMIT {USAGE_ENTITY_TREND_LIMIT}
        ),
        entity_days AS (
            SELECT {selected_keys}, to_char({timestamp}, 'YYYY-MM-DD') AS day, COUNT(*) AS count
            FROM {source} AS src
            JOIN trend_entities AS leader ON {source_match}
            WHERE {history_filter}
            GROUP BY {selected_keys}, day
        ),
        entity_history AS (
            SELECT {keys}, jsonb_object_agg(day, count) AS daily_counts
            FROM entity_days
            GROUP BY {keys}
        )
        SELECT entity_rollup.*, entity_history.daily_counts
        FROM entity_rollup
        LEFT JOIN entity_history USING ({keys})
        ORDER BY {order}
        """  # noqa: S608  # QRY-5[sql-builder]: with_sql/rollup_sql/source/timestamp/identities/volume are literal SQL passed by the two in-module callers
    )
