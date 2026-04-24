"""Admin usage summary endpoint.

``GET /api/v1/admin/usage/summary`` powers the tenant-admin usage dashboard in
the SPA. It reads from the append-only ``llm_usage_events`` table (schema in
migration ``0029_llm_usage_events``) and from the live budget counter managed
by :mod:`framework.llm.litellm_service`.

Contract with the frontend
--------------------------
The response shape (``UsageSummaryResponse``) is the source of truth — the
``snc-spa`` usage-dashboard page is built against this exact shape. Add fields
additively; do not rename or remove without a coordinated frontend change.

Tenant scoping
--------------
Every query is issued through :func:`get_database` which reads the
request-scoped tenant ContextVar (populated by the Auth0 dependency). Each
aggregation also carries an explicit ``WHERE tenant_name = :tenant``
predicate — defense in depth in case databases are ever consolidated into a
shared schema. Budget data is read via :func:`get_tenant_spend` which is
keyed by tenant.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.llm.litellm_service import get_tenant_spend
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.tenant_config_service import get_effective_monthly_budget

logger = get_logger()

router = APIRouter(prefix="/admin/usage", tags=["admin-usage"])

RangeLiteral = Literal["7d", "30d", "90d", "all"]

# Day-count lookup for the finite ranges. ``all`` is handled separately since
# it has no lower bound and no fixed number of day-bucket rows.
_RANGE_DAYS: dict[RangeLiteral, int] = {
    "7d": 7,
    "30d": 30,
    "90d": 90,
}


class UsageTotals(BaseModel):
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    requests: int = 0
    failed_requests: int = 0


class UsageBudget(BaseModel):
    limit_usd: float
    current_spend_usd: float
    remaining_usd: float
    percent_used: float


class UsageByDay(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD in UTC")
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0


class UsageByModel(BaseModel):
    provider: str
    model: str
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0


class UsageByUser(BaseModel):
    user_id: str | None
    principal_type: str
    cost_usd: float = 0.0
    requests: int = 0


class UsageByAgent(BaseModel):
    agent_id: str | None
    agent_name: str | None
    cost_usd: float = 0.0
    requests: int = 0


class UsageSummaryResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    totals: UsageTotals
    budget: UsageBudget
    by_day: list[UsageByDay]
    by_model: list[UsageByModel]
    by_user: list[UsageByUser]
    by_agent: list[UsageByAgent]


def _resolve_since(range_: RangeLiteral, now: datetime) -> datetime:
    """Lower-bound timestamp for the window. ``all`` returns epoch-UTC.

    Anchored to start-of-day UTC for finite ranges so the SQL window
    covers exactly the N calendar days seeded by ``_empty_by_day``.
    A time-precise ``now - timedelta(days=N)`` would extend a partial
    day further back, causing events on the boundary day to either
    appear as an extra row or to count in totals without a matching
    by_day row.
    """
    if range_ == "all":
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    today = now.astimezone(timezone.utc).date()
    start_day = today - timedelta(days=_RANGE_DAYS[range_] - 1)
    return datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)


def _empty_by_day(range_: RangeLiteral, now: datetime) -> list[UsageByDay]:
    """Seed ``by_day`` with zero-rows covering every day in the window.

    ``all`` has no fixed day count — return an empty list. For finite
    ranges we emit one row per calendar day (UTC) ascending so the chart
    renders a flat zero line instead of a gap when a day has no events.
    """
    if range_ == "all":
        return []
    days = _RANGE_DAYS[range_]
    today = now.astimezone(timezone.utc).date()
    return [UsageByDay(date=(today - timedelta(days=offset)).isoformat()) for offset in range(days - 1, -1, -1)]


@router.get("/summary", response_model=UsageSummaryResponse)
async def get_usage_summary(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    current_user: Auth0User = Depends(get_current_user),
) -> UsageSummaryResponse:
    """Aggregate ``llm_usage_events`` + live budget into a dashboard payload.

    Strictly tenant-scoped: every SQL query filters on ``tenant_name`` and
    the session itself is the per-tenant DB (see :func:`get_database`).
    """
    tenant = current_user.tenant_name
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)

    db = await get_database()
    params = {"tenant": tenant, "since": since}

    totals_sql = sa.text(
        """
        SELECT
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :since
        """
    )

    by_day_sql = sa.text(
        """
        SELECT
            to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COUNT(*) AS requests
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :since
        GROUP BY 1
        ORDER BY 1 ASC
        """
    )

    by_model_sql = sa.text(
        """
        SELECT
            provider,
            model_name AS model,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COUNT(*) AS requests
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :since
        GROUP BY provider, model_name
        ORDER BY cost_usd DESC
        """
    )

    by_user_sql = sa.text(
        """
        SELECT
            user_id,
            principal_type,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COUNT(*) AS requests
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :since
        GROUP BY user_id, principal_type
        ORDER BY cost_usd DESC
        """
    )

    by_agent_sql = sa.text(
        """
        SELECT
            agent_id,
            agent_name,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COUNT(*) AS requests
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :since
        GROUP BY agent_id, agent_name
        ORDER BY cost_usd DESC
        """
    )

    async with db.async_session_factory() as session:
        totals_row = (await session.execute(totals_sql, params)).mappings().one()
        by_day_rows = (await session.execute(by_day_sql, params)).mappings().all()
        by_model_rows = (await session.execute(by_model_sql, params)).mappings().all()
        by_user_rows = (await session.execute(by_user_sql, params)).mappings().all()
        by_agent_rows = (await session.execute(by_agent_sql, params)).mappings().all()

    totals = UsageTotals(
        cost_usd=float(totals_row["cost_usd"]),
        input_tokens=int(totals_row["input_tokens"]),
        output_tokens=int(totals_row["output_tokens"]),
        cached_tokens=int(totals_row["cached_tokens"]),
        cache_write_tokens=int(totals_row["cache_write_tokens"]),
        reasoning_tokens=int(totals_row["reasoning_tokens"]),
        # cached/cache_write are subsets of input_tokens; reasoning is a
        # subset of output_tokens. Match the litellm_service convention
        # (see lines 1182, 1621): total = input + output only.
        total_tokens=int(totals_row["input_tokens"]) + int(totals_row["output_tokens"]),
        requests=int(totals_row["requests"]),
        failed_requests=int(totals_row["failed_requests"]),
    )

    # Seed every day in the window with zeros, then overlay actual rows.
    # Keeps the chart gap-free without hauling a generate_series CTE around.
    by_day_index = {row.date: row for row in _empty_by_day(range_, now)}
    for row in by_day_rows:
        day = row["day"]
        by_day_index[day] = UsageByDay(
            date=day,
            cost_usd=float(row["cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            requests=int(row["requests"]),
        )
    by_day = sorted(by_day_index.values(), key=lambda d: d.date)

    by_model = [
        UsageByModel(
            provider=row["provider"],
            model=row["model"],
            cost_usd=float(row["cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            requests=int(row["requests"]),
        )
        for row in by_model_rows
    ]
    by_user = [
        UsageByUser(
            user_id=row["user_id"],
            principal_type=row["principal_type"],
            cost_usd=float(row["cost_usd"]),
            requests=int(row["requests"]),
        )
        for row in by_user_rows
    ]
    by_agent = [
        UsageByAgent(
            agent_id=row["agent_id"],
            agent_name=row["agent_name"],
            cost_usd=float(row["cost_usd"]),
            requests=int(row["requests"]),
        )
        for row in by_agent_rows
    ]

    current_spend = await get_tenant_spend(tenant)
    # Use the effective per-tenant cap (admin override or env fallback) so
    # the dashboard reflects what enforcement actually uses. Reading
    # LLM_BUDGET_PER_TENANT directly would ignore admin edits made via
    # /admin/budget.
    cap = await get_effective_monthly_budget()
    budget = UsageBudget(
        limit_usd=cap,
        current_spend_usd=current_spend,
        remaining_usd=max(cap - current_spend, 0.0),
        percent_used=(current_spend / cap * 100.0) if cap > 0 else 0.0,
    )

    logger.info(
        f"Usage summary served for tenant={tenant} range={range_}",
        event="usage.summary.served",
        data={
            "tenant": tenant,
            "range": range_,
            "requests": totals.requests,
            "cost_usd": totals.cost_usd,
            "models": len(by_model),
        },
    )

    return UsageSummaryResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        totals=totals,
        budget=budget,
        by_day=by_day,
        by_model=by_model,
        by_user=by_user,
        by_agent=by_agent,
    )
