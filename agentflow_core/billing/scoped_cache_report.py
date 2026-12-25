"""Read-only cache telemetry for a caller's verified reporting scope."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, NonNegativeInt
import sqlalchemy as sa

from agentflow_core.billing.scoped_usage_summary import ReportingCoverageUnavailable, reporting_scope_predicate
from agentflow_core.billing.usage_cache_metrics import RANGE_DAYS, UsageRange, cache_usage_fields, usage_since
from agentflow_core.billing.usage_summary import reporting_windows_cte
from agentflow_core.budget.contributions import BudgetReportingEntitlement
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.decimal_format import canonical_decimal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class CacheReportCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requests: NonNegativeInt = 0
    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0
    cached_tokens: NonNegativeInt = 0
    cache_write_tokens: NonNegativeInt = 0
    reasoning_tokens: NonNegativeInt = 0


class CacheReportTotals(CacheReportCounts):
    embedding_requests: Literal[0] = 0


class CacheReportDay(CacheReportCounts):
    date: date


class CacheReportModel(CacheReportCounts):
    provider: str
    model: str
    is_embedding: Literal[False] = False
    uncached_input_tokens: NonNegativeInt
    cache_hit_rate: float | None
    cost_usd: float
    cost_usd_exact: str


class CacheReportDayModel(CacheReportModel):
    date: date


class CacheReportComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    previous_since: date
    previous_until: date
    cache_hit_rate_change_pp: float


class ScopedCacheReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_name: str
    scope: ScopeRef
    range: UsageRange
    covered_since: date
    since: date
    coverage_limited: bool
    totals: CacheReportTotals
    by_day: list[CacheReportDay]
    by_day_model: list[CacheReportDayModel]
    by_model: list[CacheReportModel]
    comparison: CacheReportComparison | None


_COUNTERS = tuple(CacheReportCounts.model_fields)
_COUNTER_SUMS = ", ".join(f"COALESCE(SUM({field}), 0) AS {field}" for field in _COUNTERS)


def _cache_report_query(scope_sql: str) -> sa.TextClause:
    return sa.text(
        reporting_windows_cte(scope_sql=scope_sql)  # noqa: S608  # QRY-5[sql-builder]: `scope_sql` is the reporting_scope_predicate literal; `_COUNTERS`/`_COUNTER_SUMS` are model field names
        + f"""
        , model_rows AS MATERIALIZED (
            SELECT created_at, usage_day, provider, model_name, total_cost_usd, {", ".join(_COUNTERS)}
            FROM reporting_rows WHERE dimension = 'model' AND NOT is_embedding
        ), current_rows AS (
            SELECT usage_day AS date, provider, model_name AS model,
                   SUM(total_cost_usd) AS cost_usd, {_COUNTER_SUMS}
            FROM model_rows WHERE created_at >= :since
            GROUP BY usage_day, provider, model_name
        )
        SELECT (SELECT ready FROM coverage) AS ready,
            COALESCE((SELECT json_agg(current_rows ORDER BY date, provider, model)::text
                      FROM current_rows), '[]') AS rows,
            (SELECT COALESCE(SUM(input_tokens), 0) FROM model_rows WHERE created_at < :since) AS prior_input,
            (SELECT COALESCE(SUM(cached_tokens), 0) FROM model_rows WHERE created_at < :since) AS prior_cached
        """  # noqa: S608  # QRY-5[sql-builder]: `_COUNTERS`/`_COUNTER_SUMS` come from the CacheReportCounts model field names
    )


def _model_fields(provider: str, model: str, counters: dict[str, int], cost: Decimal) -> dict:
    return {
        **counters,
        **cache_usage_fields(counters["input_tokens"], counters["cached_tokens"], counters["cache_write_tokens"]),
        "provider": provider,
        "model": model,
        "cost_usd": float(cost),
        "cost_usd_exact": canonical_decimal(cost),
    }


async def load_scoped_cache_report(
    *,
    tenant: str,
    scope: ScopeRef,
    range_: UsageRange,
    covered_since: date,
    now: datetime,
    session: AsyncSession | None = None,
) -> ScopedCacheReport:
    """Read the verified tenant and scope from a single reporting snapshot."""
    if get_current_tenant() != tenant:
        raise ValueError("Cache reporting tenant does not match the active tenant.")
    now = now.astimezone(timezone.utc)
    if covered_since > now.date():
        raise ValueError("Cache reporting coverage has not started.")
    requested = usage_since(range_, now)
    since = max(requested, datetime.combine(covered_since, time.min, tzinfo=timezone.utc))
    days = RANGE_DAYS.get(range_)
    baseline = requested - timedelta(days=days) if days else None
    has_baseline = baseline is not None and baseline.date() >= covered_since
    earliest = baseline if has_baseline else since
    context = tenant_budget_context(tenant)
    entitlement = BudgetReportingEntitlement.for_attribution_subjects(
        (context.effective_attribution_subject,),
        required_lineage_subject=BudgetSubject(
            provider=scope.provider, subjectType=scope.scope_type, subjectId=scope.scope_id
        ),
    )
    scope_sql, params = reporting_scope_predicate(entitlement, context)
    hour = now.replace(minute=0, second=0, microsecond=0)
    async with asyncio.timeout(15):
        db = await get_database()
        async with session_scope(db, session) as scoped:
            row = (
                (
                    await scoped.execute(
                        _cache_report_query(scope_sql),
                        {
                            **params,
                            "tenant": tenant,
                            "since": since,
                            "earliest": earliest,
                            "today": hour.replace(hour=0),
                            "hour": hour,
                            "until": hour + timedelta(hours=1),
                        },
                    )
                )
                .mappings()
                .one()
            )
    if not row["ready"]:
        raise ReportingCoverageUnavailable("Cost reporting coverage is refreshing")

    totals = dict.fromkeys(_COUNTERS, 0)
    daily: dict[date, dict[str, int]] = defaultdict(lambda: dict.fromkeys(_COUNTERS, 0))
    models: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: dict.fromkeys(_COUNTERS, 0))
    model_costs: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    daily_models = []
    for item in json.loads(row["rows"], parse_float=Decimal):
        key = (item["provider"], item["model"])
        day = date.fromisoformat(item["date"])
        counters = {field: int(item[field]) for field in _COUNTERS}
        cost = Decimal(item["cost_usd"])
        for field, value in counters.items():
            daily[day][field] += value
            models[key][field] += value
            totals[field] += value
        model_costs[key] += cost
        daily_models.append(CacheReportDayModel(date=day, **_model_fields(*key, counters, cost)))
    if days:
        for offset in range((now.date() - since.date()).days + 1):
            daily[since.date() + timedelta(days=offset)]

    comparison = None
    if has_baseline and baseline and row["prior_input"] > 0 and totals["input_tokens"] > 0:
        comparison = CacheReportComparison(
            previous_since=baseline.date(),
            previous_until=requested.date(),
            cache_hit_rate_change_pp=100
            * (totals["cached_tokens"] / totals["input_tokens"] - int(row["prior_cached"]) / int(row["prior_input"])),
        )
    return ScopedCacheReport(
        tenant_name=tenant,
        scope=scope,
        range=range_,
        covered_since=covered_since,
        since=since.date(),
        coverage_limited=since > requested,
        totals=CacheReportTotals.model_validate(totals),
        by_day=[CacheReportDay(date=day, **daily[day]) for day in sorted(daily)],
        by_day_model=daily_models,
        by_model=[CacheReportModel(**_model_fields(*key, models[key], model_costs[key])) for key in sorted(models)],
        comparison=comparison,
    )
