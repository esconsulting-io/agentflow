"""Admin usage summary endpoint.

``GET /api/v1/admin/usage/summary`` powers the tenant-admin usage dashboard in
the SPA. It reads from the append-only ``llm_usage_events`` table (schema in
migration ``0029_llm_usage_events``), legacy ``execution_metrics`` rows for
pre-recorder history, and from the live budget counter managed by
:mod:`framework.llm.litellm_service`.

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

from app.endpoints.principal_guards import require_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import LLM_BUDGET_PER_USER
from framework.database.connection import get_database
from framework.llm.litellm_service import get_tenant_spend, get_user_spends
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_config_service import get_effective_monthly_budget
from framework.services.user_budget_service import list_user_monthly_budgets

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

_USAGE_ROWS_CTE = """
WITH range_events AS (
    SELECT MIN(created_at) AS first_event_at
    FROM llm_usage_events
    WHERE tenant_name = :tenant
      AND created_at >= :since
),
usage_rows AS (
    SELECT
        created_at,
        user_id,
        principal_type,
        agent_id,
        agent_name,
        provider,
        model_name,
        input_tokens,
        output_tokens,
        cached_tokens,
        cache_write_tokens,
        reasoning_tokens,
        total_cost_usd,
        success
    FROM llm_usage_events
    WHERE tenant_name = :tenant
      AND created_at >= :since

    UNION ALL

    SELECT
        em.timestamp AT TIME ZONE 'UTC' AS created_at,
        c.user_id,
        CASE
            WHEN legacy_principal.raw_principal_type IN ('service', 'machine', 'm2m') THEN 'service'
            WHEN legacy_principal.raw_principal_type IN ('human', 'user') THEN 'human'
            WHEN legacy_principal.raw_principal_type = 'system' THEN 'system'
            WHEN c.user_id IS NULL THEN 'system'
            ELSE 'human'
        END AS principal_type,
        c.agent_id,
        a.name AS agent_name,
        COALESCE(
            NULLIF(em.custom_metrics ->> 'primary_provider', ''),
            CASE
                WHEN legacy_model.model_name LIKE '%/%' THEN split_part(legacy_model.model_name, '/', 1)
                ELSE 'legacy'
            END
        ) AS provider,
        legacy_model.model_name,
        COALESCE(em.input_tokens, 0) AS input_tokens,
        COALESCE(em.output_tokens, 0) AS output_tokens,
        0 AS cached_tokens,
        0 AS cache_write_tokens,
        0 AS reasoning_tokens,
        COALESCE(em.total_cost, 0)::numeric AS total_cost_usd,
        COALESCE(em.success, TRUE) AS success
    FROM execution_metrics em
    JOIN conversations c ON c.id = em.conversation_id
    LEFT JOIN agents a ON a.id = c.agent_id
    CROSS JOIN range_events re
    CROSS JOIN LATERAL (
        SELECT COALESCE(
            NULLIF(em.custom_metrics ->> 'primary_model', ''),
            NULLIF(em.models_used ->> 0, ''),
            'unknown'
        ) AS model_name
    ) AS legacy_model
    CROSS JOIN LATERAL (
        SELECT NULLIF(
            LOWER(COALESCE(
                NULLIF(em.custom_metrics ->> 'principal_type', ''),
                NULLIF(em.custom_metrics ->> 'billing_principal_type', '')
            )),
            ''
        ) AS raw_principal_type
    ) AS legacy_principal
    WHERE em.timestamp >= :legacy_since
      AND (re.first_event_at IS NULL OR em.timestamp < (re.first_event_at AT TIME ZONE 'UTC'))
      AND (
          COALESCE(em.llm_calls, 0) > 0
          OR COALESCE(em.total_cost, 0) > 0
          OR COALESCE(em.input_tokens, 0) > 0
          OR COALESCE(em.output_tokens, 0) > 0
      )
)
"""


def _usage_query(select_sql: str) -> sa.TextClause:
    return sa.text(f"{_USAGE_ROWS_CTE}\n{select_sql}")


def _usage_user_id(value: object) -> str | None:
    if value is None:
        return None
    user_id = str(value).strip()
    return user_id or None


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
    monthly_budget_usd: float | None = None
    effective_monthly_budget_usd: float | None = None
    monthly_spend_usd: float = 0.0
    monthly_remaining_usd: float | None = None
    monthly_percent_used: float | None = None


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


def _month_start(now: datetime) -> datetime:
    month = now.astimezone(timezone.utc)
    return datetime(month.year, month.month, 1, tzinfo=timezone.utc)


def _legacy_since(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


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
    """Aggregate durable usage rows + live budget into a dashboard payload.

    Strictly tenant-scoped: every SQL query filters on ``tenant_name`` and
    the session itself is the per-tenant DB (see :func:`get_database`).
    """
    require_admin_principal(current_user, detail="AgentFlow admin scope required for usage summaries.")
    tenant = current_user.tenant_name
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)

    db = await get_database()
    month_since = _month_start(now)
    params = {"tenant": tenant, "since": since, "legacy_since": _legacy_since(since)}
    month_params = {"tenant": tenant, "since": month_since, "legacy_since": _legacy_since(month_since)}

    totals_sql = _usage_query(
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
        FROM usage_rows
        """
    )

    by_day_sql = _usage_query(
        """
        SELECT
            to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COUNT(*) AS requests
        FROM usage_rows
        GROUP BY 1
        ORDER BY 1 ASC
        """
    )

    by_model_sql = _usage_query(
        """
        SELECT
            provider,
            model_name AS model,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COUNT(*) AS requests
        FROM usage_rows
        GROUP BY provider, model_name
        ORDER BY cost_usd DESC
        """
    )

    by_user_sql = _usage_query(
        """
        SELECT
            user_id,
            principal_type,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COUNT(*) AS requests
        FROM usage_rows
        GROUP BY user_id, principal_type
        ORDER BY cost_usd DESC
        """
    )

    by_agent_sql = _usage_query(
        """
        SELECT
            agent_id,
            agent_name,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COUNT(*) AS requests
        FROM usage_rows
        GROUP BY agent_id, agent_name
        ORDER BY cost_usd DESC
        """
    )

    monthly_spend_sql = _usage_query(
        """
        SELECT COALESCE(SUM(total_cost_usd), 0) AS cost_usd
        FROM usage_rows
        """
    )

    monthly_user_spend_sql = _usage_query(
        """
        SELECT user_id, COALESCE(SUM(total_cost_usd), 0) AS cost_usd
        FROM usage_rows
        WHERE user_id IS NOT NULL
        GROUP BY user_id
        """
    )

    async with db.async_session_factory() as session:
        totals_row = (await session.execute(totals_sql, params)).mappings().one()
        by_day_rows = (await session.execute(by_day_sql, params)).mappings().all()
        by_model_rows = (await session.execute(by_model_sql, params)).mappings().all()
        by_user_rows = (await session.execute(by_user_sql, params)).mappings().all()
        by_agent_rows = (await session.execute(by_agent_sql, params)).mappings().all()
        monthly_spend_row = (await session.execute(monthly_spend_sql, month_params)).mappings().one()
        monthly_user_spend_rows = (await session.execute(monthly_user_spend_sql, month_params)).mappings().all()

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
    user_ids = [user_id for row in by_user_rows if (user_id := _usage_user_id(row["user_id"]))]
    user_budget_overrides = await list_user_monthly_budgets(user_ids) if user_ids else {}
    user_spends = await get_user_spends(tenant, user_ids)
    durable_user_spends = {
        user_id: float(row["cost_usd"])
        for row in monthly_user_spend_rows
        if (user_id := _usage_user_id(row["user_id"]))
    }
    cap = await get_effective_monthly_budget()
    by_user = []
    for row in by_user_rows:
        user_id = _usage_user_id(row["user_id"])
        monthly_budget = user_budget_overrides.get(user_id) if user_id else None
        user_budget = monthly_budget if monthly_budget is not None else LLM_BUDGET_PER_USER
        effective_budget = min(user_budget, cap) if user_id else None
        live_user_spend = user_spends.get(user_id, 0.0) if user_id else 0.0
        monthly_spend = max(live_user_spend, durable_user_spends.get(user_id, 0.0)) if user_id else 0.0
        by_user.append(
            UsageByUser(
                user_id=user_id,
                principal_type=row["principal_type"],
                cost_usd=float(row["cost_usd"]),
                requests=int(row["requests"]),
                monthly_budget_usd=monthly_budget,
                effective_monthly_budget_usd=effective_budget,
                monthly_spend_usd=monthly_spend,
                monthly_remaining_usd=max(effective_budget - monthly_spend, 0.0)
                if effective_budget is not None
                else None,
                monthly_percent_used=(monthly_spend / effective_budget * 100.0)
                if effective_budget and effective_budget > 0
                else (0.0 if effective_budget is not None else None),
            )
        )
    by_agent = [
        UsageByAgent(
            agent_id=row["agent_id"],
            agent_name=row["agent_name"],
            cost_usd=float(row["cost_usd"]),
            requests=int(row["requests"]),
        )
        for row in by_agent_rows
    ]

    current_spend = max(await get_tenant_spend(tenant), float(monthly_spend_row["cost_usd"]))
    # Use the effective per-tenant cap (admin override or env fallback) so
    # the dashboard reflects what enforcement actually uses. Reading
    # LLM_BUDGET_PER_TENANT directly would ignore admin edits made via
    # /admin/budget.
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
