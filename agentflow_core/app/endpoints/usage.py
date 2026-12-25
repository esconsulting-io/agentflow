"""Admin usage and cost endpoints.

``GET /api/v1/admin/usage/summary`` powers the tenant-admin Cost dashboard in
the SPA. It combines completed UTC-day rollups with today's canonical ledger
rows in one snapshot, without repricing or rewriting accounting history.
Live enforcement counters are request-gating internals and are intentionally
not part of this billing summary contract.

``GET /api/v1/admin/usage/metrics`` powers the tenant-admin Usage dashboard.
It adds operational metrics from ``conversations`` and ``conversation_parts``
for request volume, latency, sub-agent calls, tool calls, feedback, users,
agents, and hourly heatmap buckets.

Contract with the frontend
--------------------------
The response shapes (``UsageSummaryResponse`` and ``UsageMetricsResponse``) are
the source of truth. Add fields additively; do not rename or remove without a
coordinated frontend change.

Tenant scoping
--------------
Every query is issued through :func:`get_database` which reads the
request-scoped tenant ContextVar (populated by the Auth0 dependency). The
database itself is the tenant shard. Summary reads also filter their tenant
explicitly, including legacy mixed-tenant fixtures. Account-aware funding
policy remains owned by extensions, separate from these reporting reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from itertools import islice
import json
from typing import Annotated, Any, Literal, LiteralString, ParamSpec, TypeVar
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.budget import BudgetSubjectResponse, _enabled_guardrails, _reporting_entitlement
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.endpoints.scope_selection import resolve_scoped_budget_principal
from agentflow_core.app.endpoints.usage_balance import admission_balance_amounts
from agentflow_core.app.endpoints.usage_diagnostics_errors import diagnostics_authority_failure
from agentflow_core.app.endpoints.usage_events import (
    _cache_usage_row_fields,
    _iso_z,
    _money,
    _optional_float,
    router as usage_events_router,
)
from agentflow_core.app.endpoints.usage_metric_queries import (
    _sub_agent_calls_cte,
    _sub_agent_step_breakdown_ctes,
    _sub_agent_tool_counts_cte,
    _successful_execution_flag_expr,
    _tool_call_rows_cte,
    _usage_comparison_queries,
    _usage_operational_total_queries,
)
from agentflow_core.app.endpoints.usage_models import (
    PromptCompositionDay,
    PromptCompositionResponse,
    UsageBudget,
    UsageByAgent,
    UsageByDay,
    UsageByDayModel,
    UsageByModel,
    UsageByUser,
    UsageComparison,
    UsageEnforcementDiagnosticsResponse,
    UsageEnforcementQuery,
    UsageFunderDiagnostic,
    UsageHeatmapBucket,
    UsageIndividualDiagnostic,
    UsageLatencyStageMetric,
    UsageLatencyStagesResponse,
    UsageMetricDeltas,
    UsageMetricsByAgent,
    UsageMetricsByDay,
    UsageMetricsByModel,
    UsageMetricsBySubAgent,
    UsageMetricsByTool,
    UsageMetricsByUser,
    UsageMetricsComparison,
    UsageMetricsComparisonResponse,
    UsageMetricsResponse,
    UsageMetricsTotals,
    UsageSummaryResponse,
    UsageTotals,
)
from agentflow_core.app.endpoints.usage_skills import (
    SkillUsageResponse,
    decode_skill_usage_cursor,
    skill_usage_page,
)
from agentflow_core.app.endpoints.usage_stage_reads import UsageStageRead, stage_reads as _stage_reads
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.billing.metrics_rollups import active_users_by_day, duration_breakdown, model_days_cte
from agentflow_core.billing.scoped_usage_metrics import (
    CONVERSATION_BREAKDOWNS,
    EXECUTION_ACTIVITY,
    FEEDBACK_BREAKDOWNS,
    scope_usage_metrics_queries,
)
from agentflow_core.billing.scoped_usage_summary import reporting_scope_predicate
from agentflow_core.billing.skill_usage_query import skill_usage_sql
from agentflow_core.billing.usage_cache_metrics import (
    RANGE_DAYS as _RANGE_DAYS,
    UsageRange as RangeLiteral,
    cache_usage_fields as _cache_usage_fields,
    usage_since as _resolve_since,
)
from agentflow_core.billing.usage_report_queries import (
    USAGE_ENTITY_TREND_LIMIT,
    ReportQuery,
    fetch_report_rows,
    report_query,
    usage_entity_query,
    usage_rows_query,
    usage_summary_query,
)
from agentflow_core.budget.active_policy import BudgetPolicyNotProvisionedError, get_active_budget_policy_in_session
from agentflow_core.budget.diagnostics import human_remaining, read_admission_diagnostics
from agentflow_core.budget.effective_policy import resolve_effective_budget_policy
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_runtime import AuthorityNotEnrolled
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.budget.user_admission import user_caps_in_session
from agentflow_core.config.settings import (
    USAGE_METRICS_DEADLINE_SECONDS,
    USAGE_METRICS_SHARED_GATE,
)
from agentflow_core.database import PostgreSQLSessionPool
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import DatabaseBusyError, DatabaseError
from agentflow_core.database.session import DbSession
from agentflow_core.database.tenant_registry import sessions_are_admission_leases
from agentflow_core.database.usage_reporting import agent_usage_select
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution_contract import EXECUTION_RESPONSE_PART_ID_SUFFIX
from agentflow_core.identity.channel_reporting import load_channel_principal_displays
from agentflow_core.identity.display import PrincipalDisplay, load_principal_displays
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import listing_context
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.tracing import start_span
from agentflow_core.plugins.budget_principals import has_individual_budget
from agentflow_core.slack.reporting import SLACK_REPORTING_SOURCE
from agentflow_core.teams.reporting import TEAMS_REPORTING_SOURCE
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.decimal_format import canonical_decimal
from agentflow_core.utils.principal_ref import is_chat_bot_principal
from agentflow_core.utils.validation import is_unpadded_str
from agentflow_core.workers.prompt_composition_service import prompt_composition_query

logger = get_logger()

_CHANNEL_REPORTING_SOURCES = (SLACK_REPORTING_SOURCE, TEAMS_REPORTING_SOURCE)

router = APIRouter(prefix="/admin/usage", tags=["admin-usage"])

_USAGE_METRICS_QUERY_CONCURRENCY = 2
_USAGE_METRICS_QUERIES_PER_SESSION = 2
# Opt-in (USAGE_METRICS_SHARED_GATE) for unmanaged pools. Off keeps one gate per
# report there: a report never waits for another report's queries. Admission-
# leased databases always share the gate (see _execute_usage_metric_query_batch).
# Both settings are read when a report runs, so a test or operator override of this module's value applies.
# The database object owns one tenant pool in this process. Weak keys release
# the shared reporting gate when the tenant registry evicts that database instance.
_usage_metric_query_gates: WeakKeyDictionary[PostgreSQLSessionPool, asyncio.Semaphore] = WeakKeyDictionary()
_interactive_usage_metric_query_gates: WeakKeyDictionary[PostgreSQLSessionPool, asyncio.Semaphore] = WeakKeyDictionary()
_active_usage_metric_deadline: ContextVar[asyncio.Timeout | None] = ContextVar("usage_metric_deadline", default=None)
_UsageMetricQueryMode = Literal["one", "all"]
_UsageMetricQuerySpec = tuple[str, ReportQuery, dict[str, object], _UsageMetricQueryMode]
REPORTING_DEADLINE_SECONDS = 15
# Opt-in (USAGE_METRICS_DEADLINE_SECONDS). None keeps the metrics report free of
# a deadline: it completes however long its queries or a shared gate take.
_ReportingParams = ParamSpec("_ReportingParams")
_ReportingResult = TypeVar("_ReportingResult")


async def _read_usage_latency_stages(db: PostgreSQLSessionPool, sql: ReportQuery, since: datetime) -> Any:
    """Share only unfinished equal reads; completed results are never cached."""
    reads = _stage_reads.by_db.setdefault(db, {})
    read = reads.get(since)
    if read is None or read.task.done() or read.task.cancelling():
        read = UsageStageRead(
            asyncio.create_task(
                _execute_usage_metric_query_batch(db, [("latency_stages", sql, {"since": since}, "all")])
            )
        )
        reads[since] = read
    read.waiters += 1
    try:
        return (await asyncio.shield(read.task))["latency_stages"]
    finally:
        read.waiters -= 1
        if read.waiters == 0:
            if reads.get(since) is read:
                del reads[since]
            if not read.task.done() and not read.task.cancelling():
                read.task.cancel()
            await asyncio.gather(read.task, return_exceptions=True)


def _bounded_reporting_read(
    read: Callable[_ReportingParams, Awaitable[_ReportingResult]],
) -> Callable[_ReportingParams, Awaitable[_ReportingResult]]:
    """Cancel unavailable diagnostics before the SPA's 30-second timeout.

    This is not admission and must never substitute zero/partial balances for
    an unavailable read. The async deadline also covers pool waits and Redis.
    """

    @wraps(read)
    async def bounded(*args: _ReportingParams.args, **kwargs: _ReportingParams.kwargs) -> _ReportingResult:
        try:
            async with asyncio.timeout(REPORTING_DEADLINE_SECONDS):
                return await read(*args, **kwargs)
        except TimeoutError as exc:
            logger.warning(
                "Cost reporting read timed out", event="usage.reporting.timeout", data={"read": read.__name__}
            )
            message = "Cost reporting is taking too long. Please retry."
            raise ApiError(504, ErrorCode.COST_REPORT_TIMEOUT, message, headers={"Retry-After": "30"}) from exc

    return bounded


@asynccontextmanager
async def _usage_metric_deadline() -> AsyncIterator[None]:
    # A report owns one deadline across aggregation and principal enrichment.
    # Standalone query batches (including latency stages) own their own budget.
    if _active_usage_metric_deadline.get() is not None:
        yield
        return
    try:
        async with asyncio.timeout(USAGE_METRICS_DEADLINE_SECONDS) as deadline:
            token = _active_usage_metric_deadline.set(deadline)
            try:
                yield
            finally:
                _active_usage_metric_deadline.reset(token)
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        logger.warning("Usage metrics read timed out", event="usage.metrics.timeout")
        message = "Usage reporting is taking too long. Please retry."
        raise ApiError(504, ErrorCode.USAGE_TIMEOUT, message, headers={"Retry-After": "30"}) from exc


def _bounded_usage_metric_read(
    read: Callable[_ReportingParams, Awaitable[_ReportingResult]],
) -> Callable[_ReportingParams, Awaitable[_ReportingResult]]:
    @wraps(read)
    async def bounded(*args: _ReportingParams.args, **kwargs: _ReportingParams.kwargs) -> _ReportingResult:
        async with _usage_metric_deadline():
            return await read(*args, **kwargs)

    return bounded


def _usage_metric_query_gate(db: PostgreSQLSessionPool, *, interactive: bool = False) -> asyncio.Semaphore:
    # Managed pools share two reporting leases per database. Acquire this gate before session admission so
    # overlapping reports queue without exhausting tenant capacity. Unmanaged pools retain a per-report gate unless
    # opted in. Two readers outperformed four on a million-event report by reducing I/O and sort contention, while
    # leaving capacity for foreground requests. One separate interactive lease keeps drill-ins out of the bulk queue.
    concurrency = 1 if interactive else _USAGE_METRICS_QUERY_CONCURRENCY
    if USAGE_METRICS_SHARED_GATE or sessions_are_admission_leases(db):
        gates = _interactive_usage_metric_query_gates if interactive else _usage_metric_query_gates
        semaphore = gates.get(db)
        if semaphore is None:
            semaphore = asyncio.Semaphore(concurrency)
            gates[db] = semaphore
        return semaphore
    return asyncio.Semaphore(concurrency)


async def _execute_usage_metric_query_batch(
    db: PostgreSQLSessionPool,
    specs: list[_UsageMetricQuerySpec],
    *,
    interactive: bool = False,
) -> dict[str, Any]:
    semaphore = _usage_metric_query_gate(db, interactive=interactive)
    admission_leases = sessions_are_admission_leases(db)

    pending = iter(specs)
    if admission_leases:
        # A lease is held for one query, as before queries shared a session, so
        # other tenant sessions waiting on bounded admission are not starved.
        bundle_size = 1
    else:
        bundle_size = min(_USAGE_METRICS_QUERIES_PER_SESSION, max(1, len(specs) // _USAGE_METRICS_QUERY_CONCURRENCY))

    async def _execute_worker() -> dict[str, Any]:
        results: dict[str, Any] = {}
        with start_span("usage.metrics.worker"):
            while bundle := list(islice(pending, bundle_size)):
                # Release between bundles so other pool users can progress.
                async with semaphore, session_scope(db, None) as session:
                    for name, statement, query_params, mode in bundle:
                        try:
                            with (
                                start_span("usage.metrics.query", resource=name),
                                start_span("usage.metrics.execute", resource=name),
                            ):
                                results[name] = await fetch_report_rows(session, statement, query_params, mode)
                        except DatabaseError as exc:
                            raise RuntimeError(f"Usage metric query {name!r} failed") from exc
        return results

    tasks = [asyncio.create_task(_execute_worker()) for _ in range(min(len(specs), _USAGE_METRICS_QUERY_CONCURRENCY))]
    try:
        # A configured deadline includes reporting-gate and connection-pool waits in the same budget. Without one
        # (the default) the batch waits for its turn: every gate slot is released after one bounded bundle and a
        # worker never holds a slot while waiting for another.
        async with _usage_metric_deadline():
            return {name: rows for result in await asyncio.gather(*tasks) for name, rows in result.items()}
    finally:
        # Drain cleanup on failure, deadline, or caller cancellation before
        # returning; no query task may retain a session after its batch exits.
        for task in tasks:
            # gather already cancels children on caller cancellation; a second cancel can break asyncpg's cleanup.
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _usage_user_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"usage user_id must be str or None, got {type(value).__name__}")
    if not value or not value.strip():
        return None
    return value


def _user_budget_lookup_id(user_id: str | None) -> str | None:
    return user_id if user_id is not None and is_unpadded_str(user_id) else None


_DAY_LABELS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def _month_start(now: datetime) -> datetime:
    month = now.astimezone(timezone.utc)
    return datetime(month.year, month.month, 1, tzinfo=timezone.utc)


def _percent_change(current: Decimal | int | float | None, baseline: Decimal | int | float | None) -> float | None:
    if current is None or baseline is None:
        return None
    if baseline == 0:
        return 0.0 if current == 0 else None
    return float((Decimal(str(current)) - Decimal(str(baseline))) / Decimal(str(baseline)) * 100)


def _history_since(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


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


def _empty_metrics_by_day(range_: RangeLiteral, now: datetime) -> list[UsageMetricsByDay]:
    if range_ == "all":
        return []
    days = _RANGE_DAYS[range_]
    today = now.astimezone(timezone.utc).date()
    return [UsageMetricsByDay(date=(today - timedelta(days=offset)).isoformat()) for offset in range(days - 1, -1, -1)]


def _safe_percent(numerator: int | float, denominator: int | float) -> float | None:
    if denominator <= 0:
        return None
    return float(numerator) / float(denominator) * 100.0


def _execution_success_rate(successful_calls: int, failed_calls: int) -> float | None:
    """Return success among executions that actually completed as success/failure."""
    return _safe_percent(successful_calls, successful_calls + failed_calls)


def _heatmap_seed() -> dict[tuple[int, int], UsageHeatmapBucket]:
    return {
        (day, hour): UsageHeatmapBucket(day_of_week=day, day_label=_DAY_LABELS[day], hour_utc=hour)
        for day in range(7)
        for hour in range(24)
    }


router.include_router(usage_events_router)


async def _admission_diagnostics_response(
    current_user: AuthenticatedPrincipal,
    *,
    limit: int = 500,
    cursor: str | None = None,
    user_ids: list[str] | None = None,
    session: DbSession | None = None,
) -> UsageEnforcementDiagnosticsResponse:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for usage enforcement diagnostics."
    )
    context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    db = await get_database()
    try:
        page = await read_admission_diagnostics(
            db.async_session_factory,
            tenant=current_user.tenant_name,
            context=context,
            limit=limit,
            cursor=cursor,
            user_ids=user_ids,
        )
    except (AuthorityNotEnrolled, AuthorityUnavailable, BudgetPolicyNotProvisionedError) as exc:
        message, headers = diagnostics_authority_failure(exc)
        raise ApiError(503, ErrorCode.ADMISSION_DIAGNOSTICS_UNAVAILABLE, message, headers=headers) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.ADMISSION_DIAGNOSTICS_INVALID, str(exc)) from exc
    state, fence = page.funder, page.funder.fence
    can_update_user = "user" in _enabled_guardrails(current_user)
    async with _usage_metric_query_gate(db), session_scope(db, session) as scoped:
        bot_displays = await load_channel_principal_displays(
            scoped,
            sources=_CHANNEL_REPORTING_SOURCES,
            tenant=current_user.tenant_name,
            principal_ids=[row.user_id for row in page.principals],
        )
    return UsageEnforcementDiagnosticsResponse(
        scope_key=page.scope_key,
        tenant_name=current_user.tenant_name,
        period_start=fence.period_start.isoformat(),
        observed_at=page.observed_at.isoformat(),
        chat_enforcement_enabled=True,
        policy_id=page.policy_id,
        policy_version=page.policy_version,
        primary_budget=UsageFunderDiagnostic(
            subject=BudgetSubjectResponse.model_validate(context.funder_subject.model_dump()),
            generation=str(fence.generation),
            policy_digest=fence.policy_digest,
            active_attempts=state.active_attempts,
            **admission_balance_amounts(state.settled_usd, state.reserved_usd, fence.cap_usd, state.available_usd),
        ),
        user_budget_enabled=page.user_budget_enabled,
        projection_revision=page.projection_revision,
        principals=[
            UsageIndividualDiagnostic(
                principal_id=row.user_id,
                principal_kind="service" if is_chat_bot_principal(row.user_id) else "human",
                principal=bot_displays.get(row.user_id),
                limit_enabled=row.cap is not None,
                can_update=can_update_user or is_chat_bot_principal(row.user_id),
                **admission_balance_amounts(row.settled, row.reserved, row.cap, human_remaining(row)),
            )
            for row in page.principals
        ],
        next_cursor=page.next_cursor,
    )


@router.get("/enforcement-reconciliation", response_model=UsageEnforcementDiagnosticsResponse)
@_bounded_reporting_read
async def get_usage_enforcement_reconciliation(
    limit: Annotated[int, Query(ge=1, le=500)] = 500,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
    current_user: AuthenticatedPrincipal = Depends(resolve_scoped_budget_principal),
) -> UsageEnforcementDiagnosticsResponse:
    """Sequential monthly admission observations for the tenant's human and bot roster."""
    return await _admission_diagnostics_response(current_user, limit=limit, cursor=cursor)


@router.post("/enforcement-reconciliation/query", response_model=UsageEnforcementDiagnosticsResponse)
@_bounded_reporting_read
async def query_usage_enforcement_reconciliation(
    request: UsageEnforcementQuery,
    # resolve_scoped_budget_principal applies the same check before binding the selected scope.
    current_user: AuthenticatedPrincipal = authorize(
        TENANT_ADMIN,
        detail="Tenant admin permission required for budget settings.",
        principal=Depends(resolve_scoped_budget_principal),
    ),
) -> UsageEnforcementDiagnosticsResponse:
    """Read a bounded visible-user batch without putting hundreds of IDs in a URL."""
    return await _admission_diagnostics_response(current_user, user_ids=request.user_ids)


@router.get("/summary", response_model=UsageSummaryResponse)
@_bounded_reporting_read
async def get_usage_summary(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    current_user: AuthenticatedPrincipal = Depends(resolve_scoped_budget_principal),
) -> UsageSummaryResponse:
    """Aggregate durable usage rows and monthly cap settings into a dashboard payload.

    Strictly tenant-scoped: every SQL query filters on ``tenant_name`` and
    the session itself is the per-tenant DB (see :func:`get_database`).
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage summaries.")
    tenant = current_user.tenant_name
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)

    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    scope_sql, scope_params = reporting_scope_predicate(entitlement, context)

    db = await get_database()
    month_since = _month_start(now)
    previous_since = since - timedelta(days=_RANGE_DAYS[range_]) if range_ != "all" else since
    previous_month_since = _month_start(month_since - timedelta(days=1))
    previous_month_until = min(previous_month_since + timedelta(days=now.day), month_since)
    queries = _summary_queries()
    async with session_scope(db, None) as session:
        with start_span("usage.summary.ledger"):
            row = await fetch_report_rows(
                session,
                usage_summary_query(queries, scope_sql=scope_sql),
                {
                    "tenant": tenant,
                    "since": since,
                    "month_since": month_since,
                    "earliest": min(since, previous_since, previous_month_since),
                    "previous_since": previous_since,
                    "previous_month_since": previous_month_since,
                    "previous_month_until": previous_month_until,
                    "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
                    "hour": now.replace(minute=0, second=0, microsecond=0),
                    "until": now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
                    **scope_params,
                },
                "one",
            )
    # Cast JSON to text in SQL so the driver cannot round NUMERIC through
    # binary floats before exact money reaches the response serializer.
    if not row["ready"]:
        message = "Historical cost summaries are refreshing. Please retry."
        raise ApiError(503, ErrorCode.USAGE_SUMMARY_REFRESHING, message, headers={"Retry-After": "30"})
    sections = {name: json.loads(value, parse_float=Decimal) for name, value in row.items() if name != "ready"}
    totals_row = sections["totals"][0]
    by_day_rows = sections["by_day"]
    by_day_model_rows = sections["by_day_model"]
    by_model_rows = sections["by_model"]
    by_user_rows = sections["by_user"]
    by_agent_rows = sections["by_agent"]
    monthly_spend_row = sections["monthly_spend"][0]
    monthly_user_spend_rows = sections["monthly_user_spend"]

    embedding_requests = int(totals_row["embedding_requests"])
    embedding_cost_usd = _money(totals_row["embedding_cost_usd"])
    totals = UsageTotals(
        cost_usd=_money(totals_row["cost_usd"]),
        input_tokens=int(totals_row["input_tokens"]),
        output_tokens=int(totals_row["output_tokens"]),
        **_cache_usage_row_fields(totals_row),
        reasoning_tokens=int(totals_row["reasoning_tokens"]),
        # cached/cache_write are subsets of input_tokens; reasoning is a
        # subset of output_tokens. Match the litellm_service convention
        # (see lines 1182, 1621): total = input + output only.
        total_tokens=int(totals_row["input_tokens"]) + int(totals_row["output_tokens"]),
        requests=int(totals_row["requests"]),
        failed_requests=int(totals_row["failed_requests"]),
        embedding_requests=embedding_requests,
        embedding_cost_usd=embedding_cost_usd,
    )

    by_day, by_day_model, by_model = _summary_breakdowns(
        range_=range_,
        now=now,
        by_day_rows=by_day_rows,
        by_day_model_rows=by_day_model_rows,
        by_model_rows=by_model_rows,
    )
    by_user, cap = await _summary_users(
        monthly_user_spend_rows=monthly_user_spend_rows,
        by_user_rows=by_user_rows,
        db=db,
        tenant=tenant,
        entitlement=entitlement,
        context=context,
    )
    by_agent = [
        UsageByAgent(
            agent_id=row["agent_id"],
            agent_name=row["agent_name"],
            cost_usd=_money(row["cost_usd"]),
            requests=int(row["requests"]),
        )
        for row in by_agent_rows
    ]

    durable_spend = _money(monthly_spend_row["cost_usd"])
    # Financial history uses recorded charges. Live reservations are served by enforcement diagnostics.
    budget = UsageBudget(
        tenant_cap_usd=cap,
        tenant_cap_usd_exact=cap,
        recorded_monthly_cost_usd=durable_spend,
        recorded_monthly_cost_usd_exact=durable_spend,
        remaining_usd=max(cap - durable_spend, Decimal(0)),
        remaining_usd_exact=max(cap - durable_spend, Decimal(0)),
        percent_used=float(durable_spend / cap * Decimal(100)) if cap > 0 else 0.0,
    )

    comparison = _summary_comparison(
        sections=sections,
        by_model=by_model,
        range_=range_,
        previous_since=previous_since,
        since=since,
        previous_month_since=previous_month_since,
        previous_month_until=previous_month_until,
        totals=totals,
        durable_spend=durable_spend,
    )

    logger.info(
        f"Usage summary served for tenant={tenant} range={range_}",
        event="usage.summary.served",
        data={
            "tenant": tenant,
            "range": range_,
            "requests": totals.requests,
            "cost_usd": canonical_decimal(totals.cost_usd),
            "models": len(by_model),
        },
    )

    return UsageSummaryResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        totals=totals,
        budget=budget,
        comparison=comparison,
        by_day=by_day,
        by_day_model=by_day_model,
        by_model=by_model,
        by_user=by_user,
        by_agent=by_agent,
    )


def _summary_queries() -> dict[str, str]:
    totals_sql = """
        SELECT
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COALESCE(SUM(requests), 0) AS requests,
            COALESCE(SUM(failed_requests), 0) AS failed_requests,
            COALESCE(SUM(embedding_requests), 0) AS embedding_requests,
            COALESCE(SUM(embedding_cost_usd), 0) AS embedding_cost_usd
        FROM usage_rows
        """

    by_day_sql = """
        SELECT
            to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(requests), 0) AS requests
        FROM usage_rows
        GROUP BY 1
        ORDER BY 1 ASC
        """

    by_day_model_sql = """
        SELECT
            to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
            provider,
            model_name AS model,
            is_embedding,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COALESCE(SUM(requests), 0) AS requests
        FROM usage_rows
        WHERE NOT is_embedding
        GROUP BY 1, provider, model_name, is_embedding
        ORDER BY 1 ASC, cost_usd DESC, model_name ASC
        """

    by_model_sql = """
        SELECT
            provider,
            model_name AS model,
            is_embedding,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COALESCE(SUM(requests), 0) AS requests
        FROM usage_rows
        GROUP BY provider, model_name, is_embedding
        ORDER BY cost_usd DESC
        """

    by_user_sql = """
        SELECT
            user_id,
            CASE
                WHEN COUNT(DISTINCT COALESCE(principal_type, 'unknown')) = 1
                    THEN MAX(COALESCE(principal_type, 'unknown'))
                ELSE 'mixed'
            END AS principal_type,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(requests), 0) AS requests
        FROM usage_rows
        GROUP BY COALESCE(user_id, principal_type), user_id
        ORDER BY cost_usd DESC
        """

    by_agent_sql = str(
        agent_usage_select(
            """
            COALESCE(SUM(usage_rows.total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(requests), 0) AS requests
            """,
            "cost_usd DESC",
        )
    )

    monthly_spend_sql = """
        SELECT
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd
        FROM usage_rows
        """

    monthly_user_spend_sql = """
        SELECT
            user_id,
            CASE
                WHEN COUNT(DISTINCT COALESCE(principal_type, 'unknown')) = 1
                    THEN MAX(COALESCE(principal_type, 'unknown'))
                ELSE 'mixed'
            END AS principal_type,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd
        FROM usage_rows
        WHERE user_id IS NOT NULL
        GROUP BY user_id
        """

    comparison_sql = """
        SELECT
            COALESCE(SUM(total_cost_usd) FILTER (WHERE prior_range), 0) AS cost_usd,
            COALESCE(SUM(requests) FILTER (WHERE prior_range), 0) AS requests,
            COALESCE(SUM(input_tokens) FILTER (WHERE prior_range), 0) AS input_tokens,
            COALESCE(SUM(output_tokens) FILTER (WHERE prior_range), 0) AS output_tokens,
            COALESCE(SUM(input_tokens) FILTER (WHERE prior_range AND NOT is_embedding), 0) AS llm_input_tokens,
            COALESCE(SUM(cached_tokens) FILTER (WHERE prior_range AND NOT is_embedding), 0) AS cached_tokens,
            COALESCE(SUM(total_cost_usd) FILTER (WHERE prior_month), 0) AS monthly_cost_usd
        FROM (
            SELECT *, created_at >= :previous_since AND created_at < :since AS prior_range,
                created_at >= :previous_month_since AND created_at < :previous_month_until AS prior_month
            FROM usage_rows
        ) periods
    """

    queries = {
        "totals": totals_sql,
        "comparison": comparison_sql,
        "by_day": by_day_sql,
        "by_day_model": by_day_model_sql,
        "by_model": by_model_sql,
        "by_user": by_user_sql,
        "by_agent": by_agent_sql,
        "monthly_spend": monthly_spend_sql,
        "monthly_user_spend": monthly_user_spend_sql,
    }
    return queries


def _summary_breakdowns(*, range_: RangeLiteral, now, by_day_rows, by_day_model_rows, by_model_rows):
    # Seed every day in the window with zeros, then overlay actual rows.
    # Keeps the chart gap-free without hauling a generate_series CTE around.
    by_day_index = {row.date: row for row in _empty_by_day(range_, now)}
    for row in by_day_rows:
        day = row["day"]
        by_day_index[day] = UsageByDay(
            date=day,
            cost_usd=_money(row["cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            requests=int(row["requests"]),
        )
    by_day = sorted(by_day_index.values(), key=lambda d: d.date)

    by_day_model = [
        UsageByDayModel(
            date=row["day"],
            provider=row["provider"],
            model=row["model"],
            is_embedding=row["is_embedding"],
            cost_usd=_money(row["cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            **_cache_usage_row_fields(row),
            reasoning_tokens=int(row["reasoning_tokens"]),
            requests=int(row["requests"]),
        )
        for row in by_day_model_rows
    ]

    by_model = [
        UsageByModel(
            provider=row["provider"],
            model=row["model"],
            is_embedding=row["is_embedding"],
            cost_usd=_money(row["cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            **_cache_usage_row_fields(row),
            reasoning_tokens=int(row["reasoning_tokens"]),
            requests=int(row["requests"]),
        )
        for row in by_model_rows
    ]
    return by_day, by_day_model, by_model


async def _summary_users(*, monthly_user_spend_rows, by_user_rows, db, tenant, entitlement, context):
    monthly_user_spend_by_id = {
        user_id: row for row in monthly_user_spend_rows if (user_id := _usage_user_id(row["user_id"]))
    }
    user_ids_set: set[str] = set(monthly_user_spend_by_id)
    for row in by_user_rows:
        user_id = _usage_user_id(row["user_id"])
        if user_id:
            user_ids_set.add(user_id)
    async with _usage_metric_query_gate(db), session_scope(db, None) as session:
        bot_displays = await load_channel_principal_displays(
            session,
            sources=_CHANNEL_REPORTING_SOURCES,
            tenant=tenant,
            principal_ids=sorted(user_ids_set),
            include_roster=entitlement.mode == "all",
        )
        if entitlement.mode == "all":
            user_ids_set.update(bot_displays)
        user_ids = sorted(user_ids_set)
        budget_ids = [user_id for user_id in user_ids if _user_budget_lookup_id(user_id) is not None]
        try:
            policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        except BudgetPolicyNotProvisionedError as exc:
            raise ApiError(503, ErrorCode.BUDGET_NOT_PROVISIONED, "Budget policy is not provisioned.") from exc
        user_caps = await user_caps_in_session(session, policy=policy, user_ids=budget_ids)
        cap = resolve_effective_budget_policy(budget_context=context, active_template=policy).document.monthly_cap_usd
    durable_user_spends = {user_id: _money(row["cost_usd"]) for user_id, row in monthly_user_spend_by_id.items()}
    by_user = []

    def append_user_row(
        *,
        user_id: str | None,
        principal_type: str,
        range_cost_usd: Decimal,
        range_requests: int,
    ) -> None:
        budget_lookup_id = _user_budget_lookup_id(user_id)
        budget_editable = budget_lookup_id is not None and has_individual_budget(principal_type, budget_lookup_id)
        user_cap = user_caps.get(budget_lookup_id) if budget_editable and budget_lookup_id is not None else None
        durable_user_spend = durable_user_spends.get(user_id, Decimal(0)) if user_id else Decimal(0)
        recorded_monthly_spend = durable_user_spend if user_id else Decimal(0)
        by_user.append(
            UsageByUser(
                user_id=user_id,
                principal_type=principal_type,
                principal=bot_displays.get(user_id) if user_id is not None else None,
                cost_usd=range_cost_usd,
                requests=range_requests,
                budget_editable=budget_editable,
                user_cap_usd=user_cap,
                tenant_cap_usd=cap,
                recorded_monthly_cost_usd=durable_user_spend,
                user_cap_remaining_usd=max(_money(user_cap) - recorded_monthly_spend, Decimal(0))
                if user_cap is not None
                else None,
                user_cap_percent_used=(float(recorded_monthly_spend / user_cap * Decimal(100)) if user_cap > 0 else 0.0)
                if user_cap is not None
                else None,
            )
        )

    emitted_user_ids: set[str] = set()
    for row in by_user_rows:
        user_id = _usage_user_id(row["user_id"])
        if user_id:
            emitted_user_ids.add(user_id)
        append_user_row(
            user_id=user_id,
            principal_type=row["principal_type"],
            range_cost_usd=_money(row["cost_usd"]),
            range_requests=int(row["requests"]),
        )
    monthly_only_user_ids = [user_id for user_id in user_ids if user_id not in emitted_user_ids]
    monthly_only_user_ids.sort(
        key=lambda user_id: (
            -durable_user_spends.get(user_id, Decimal(0)),
            user_id,
        )
    )
    for user_id in monthly_only_user_ids:
        monthly_user_row = monthly_user_spend_by_id.get(user_id)
        append_user_row(
            user_id=user_id,
            principal_type=monthly_user_row["principal_type"] if monthly_user_row is not None else "service",
            range_cost_usd=Decimal(0),
            range_requests=0,
        )
    return by_user, cap


def _summary_comparison(
    *,
    sections,
    by_model,
    range_: RangeLiteral,
    previous_since,
    since,
    previous_month_since,
    previous_month_until,
    totals,
    durable_spend,
) -> UsageComparison:
    previous = sections["comparison"][0]

    llm_rows = [row for row in by_model if not row.is_embedding]
    current_input = sum(row.input_tokens for row in llm_rows)
    current_cached = sum(row.cached_tokens for row in llm_rows)
    previous_input = int(previous["llm_input_tokens"])
    rate_change = (
        100 * (current_cached / current_input - int(previous["cached_tokens"]) / previous_input)
        if current_input > 0 and previous_input > 0
        else None
    )
    comparison = UsageComparison(
        previous_since=previous_since.isoformat() if range_ != "all" else None,
        previous_until=since.isoformat() if range_ != "all" else None,
        previous_month_since=previous_month_since.isoformat(),
        previous_month_until=previous_month_until.isoformat(),
        cost_percent_change=_percent_change(totals.cost_usd, _money(previous["cost_usd"])) if range_ != "all" else None,
        requests_percent_change=_percent_change(totals.requests, int(previous["requests"]))
        if range_ != "all"
        else None,
        input_tokens_percent_change=_percent_change(totals.input_tokens, int(previous["input_tokens"]))
        if range_ != "all"
        else None,
        output_tokens_percent_change=_percent_change(totals.output_tokens, int(previous["output_tokens"]))
        if range_ != "all"
        else None,
        cache_hit_rate_change_pp=rate_change if range_ != "all" else None,
        monthly_cost_percent_change=_percent_change(durable_spend, _money(previous["monthly_cost_usd"])),
    )
    return comparison


def _usage_comparison_values(rows: Mapping[str, Any], window: str) -> dict[str, int | float | None]:
    usage = rows[f"{window}_usage_totals"]
    tools = rows[f"{window}_tool_totals"]
    latency = rows[f"{window}_latency_totals"]
    requests = int(usage["requests"])
    users = int(rows[f"{window}_conversation_activity"]["active_users"])
    return {
        "requests": requests,
        "active_users": users,
        "conversations": int(rows[f"{window}_conversation_activity"]["conversations"]),
        "input_tokens": int(usage["input_tokens"]),
        "output_tokens": int(usage["output_tokens"]),
        "total_tokens": int(usage["input_tokens"]) + int(usage["output_tokens"]),
        "success_rate": _safe_percent(requests - int(usage["failed_requests"]), requests),
        "requests_per_active_user": requests / users if users else None,
        "tool_calls": int(tools["tool_calls"]),
        "p95_tool_duration_ms": _optional_float(tools["p95_tool_duration_ms"]),
        "sub_agent_calls": int(latency["sub_agent_calls"]),
        **{
            key: _optional_float(usage[key])
            for key in ("avg_request_duration_ms", "p50_request_duration_ms", "p95_request_duration_ms")
        },
        **{
            key: _optional_float(latency[key])
            for key in (
                "avg_sub_agent_duration_ms",
                "avg_sub_agent_reasoning_duration_ms",
                "avg_sub_agent_response_duration_ms",
                "avg_sub_agent_nested_tool_duration_ms",
                "avg_tool_calls_per_sub_agent_call",
            )
        },
    }


@router.get("/metrics/comparison", response_model=UsageMetricsComparisonResponse)
@_bounded_usage_metric_read
async def get_usage_metrics_comparison(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    since: Annotated[AwareDatetime, Query(description="UTC window start returned by the main metrics response.")],
    range_: Annotated[RangeLiteral, Query(alias="range", description="Time window: 7d|30d|90d|all")] = "7d",
) -> UsageMetricsComparisonResponse:
    """Compare tile totals across two equal UTC calendar windows."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage metrics.")
    tenant = current_user.tenant_name
    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    now = datetime.now(timezone.utc)
    current_since = _resolve_since(range_, now)
    if since != current_since:
        raise ApiError(422, ErrorCode.USAGE_WINDOW_MISMATCH, "The Usage window does not match the selected range.")
    if range_ == "all":
        return UsageMetricsComparisonResponse(range=range_, since=since, comparison=None)

    days = timedelta(days=_RANGE_DAYS[range_])
    previous_since = since - days
    specs: list[_UsageMetricQuerySpec] = []
    queries = _usage_comparison_queries()
    for window, start, end in (("current", since, since + days), ("previous", previous_since, since)):
        params = {
            "tenant": tenant,
            "since": start,
            "until": end,
            "history_since": _history_since(start),
            "history_until": _history_since(end),
        }
        specs.extend((f"{window}_{name}", query, params, "one") for name, query in queries.items())

    db = await get_database()
    try:
        rows = await _execute_usage_metric_query_batch(db, scope_usage_metrics_queries(specs, entitlement, context))
    except DatabaseBusyError:
        raise
    except RuntimeError as exc:
        logger.error("Failed to load usage comparisons", event="usage.metrics.comparison_failed")
        raise ApiError(500, ErrorCode.USAGE_COMPARISON_FAILED, "Failed to load usage comparisons") from exc

    current = _usage_comparison_values(rows, "current")
    previous = _usage_comparison_values(rows, "previous")
    current_rate = current.pop("success_rate")
    previous_rate = previous.pop("success_rate")
    comparison = UsageMetricDeltas.model_validate(
        {
            "previous_since": previous_since.isoformat(),
            "previous_until": since.isoformat(),
            "success_rate_percentage_point_change": (
                current_rate - previous_rate if current_rate is not None and previous_rate is not None else None
            ),
            **{f"{key}_percent_change": _percent_change(value, previous[key]) for key, value in current.items()},
        }
    )
    return UsageMetricsComparisonResponse(range=range_, since=since, comparison=comparison)


@router.get("/metrics/skills", response_model=SkillUsageResponse)
@_bounded_usage_metric_read
async def get_skill_usage(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    range_: Annotated[RangeLiteral, Query(alias="range")] = "7d",
    skill_name: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=100_000, deprecated=True, description=DEPRECATED_OFFSET)] = 0,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
) -> SkillUsageResponse:
    """Bundle calls, or read-only file activity for one exact requested skill name.

    Names come from recorded requests, including unsuccessful guesses, rather
    than the current catalog. Removed skills remain visible in historical usage.
    Rows rank by calls, then by a stable digest of the name and file (unnamed
    rows last); ``next_cursor`` resumes after the last row and keeps the first
    page's window start, so later pages do not drift as ``range`` slides.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage metrics.")
    skip = legacy_offset(offset, cursor)
    tenant = current_user.tenant_name
    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    cursor_context = listing_context(
        listing="skill_usage",
        tenant=tenant,
        caller=current_user.user_id,
        budget_context=repr(context),
        range=range_,
        skill_name=skill_name,
    )
    after = decode_skill_usage_cursor(cursor, context=cursor_context) if cursor is not None else None
    since = after.since if after is not None else _resolve_since(range_, datetime.now(timezone.utc))
    sql = skill_usage_sql(
        skill_name_filter=skill_name is not None,
        successful_flag=_successful_execution_flag_expr(request_alias="req", response_alias="resp"),
        keyset=after is not None,
        legacy_offset=skip,
    )
    params: dict[str, object] = {
        "tenant": tenant,
        "history_since": _history_since(since),
        "skill_name": skill_name,
        "limit": limit + 1,
        "legacy_offset": skip,
        "response_part_id_suffix": EXECUTION_RESPONSE_PART_ID_SUFFIX,
        **(after.params() if after is not None else {}),
    }
    db = await get_database()
    try:
        results = await _execute_usage_metric_query_batch(
            db,
            scope_usage_metrics_queries([("skill_usage", sql, params, "all")], entitlement, context),
            interactive=True,
        )
    except DatabaseBusyError:
        raise
    except RuntimeError as exc:
        logger.error("Failed to load skill usage", event="skill_usage_query_failed")
        raise ApiError(500, ErrorCode.SKILL_USAGE_FAILED, "Failed to load skill usage") from exc
    return skill_usage_page(
        results["skill_usage"], range_=range_, since=since, limit=limit, cursor_context=cursor_context
    )


@router.get("/metrics", response_model=UsageMetricsResponse)
@_bounded_usage_metric_read
async def get_usage_metrics(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    range_: Annotated[RangeLiteral, Query(alias="range", description="Time window: 7d|30d|90d|all")] = "7d",
    top_limit: Annotated[
        int, Query(ge=10, le=500, description="Maximum rows per top-level model/tool/user/agent rollup.")
    ] = 100,
    include_comparison: Annotated[bool, Query(description="Include headline comparisons in this response.")] = True,
) -> UsageMetricsResponse:
    """Aggregate operational usage within the verified reporting selection."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage metrics.")
    tenant = current_user.tenant_name
    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)
    metric_rows, previous_since, db = await _load_usage_metrics(
        tenant=tenant,
        since=since,
        top_limit=top_limit,
        entitlement=entitlement,
        context=context,
        include_comparison=include_comparison,
        range_=range_,
    )
    usage_totals_row, *by_model_rows = metric_rows["request_metrics"]
    conversation_activity_row = metric_rows["conversation_activity"]
    tool_totals_row = metric_rows["tool_totals"]
    latency_totals_row = metric_rows["latency_totals"]
    feedback_totals_row = metric_rows["feedback_totals"]
    usage_by_day_rows = metric_rows["usage_by_day"]
    active_users_by_day_rows = metric_rows["active_users_by_day"]
    sub_agents_by_day_rows = metric_rows["sub_agents_by_day"]
    by_tool_rows = metric_rows["by_tool"]
    by_sub_agent_rows = metric_rows["by_sub_agent"]
    usage_by_user_rows = metric_rows["usage_by_user"]
    usage_by_agent_rows = metric_rows["usage_by_agent"]
    usage_heatmap_rows = metric_rows["usage_heatmap"]

    totals = _metrics_totals(
        usage_totals_row=usage_totals_row,
        conversation_activity_row=conversation_activity_row,
        tool_totals_row=tool_totals_row,
        latency_totals_row=latency_totals_row,
        feedback_totals_row=feedback_totals_row,
    )

    by_day = _daily_metrics(
        range_=range_,
        now=now,
        usage_by_day_rows=usage_by_day_rows,
        metric_rows=metric_rows,
        active_users_by_day_rows=active_users_by_day_rows,
        sub_agents_by_day_rows=sub_agents_by_day_rows,
    )

    by_model, by_tool, by_sub_agent = _metrics_breakdowns(by_model_rows, by_tool_rows, by_sub_agent_rows)

    by_user = await _metrics_by_user(
        usage_by_user_rows=usage_by_user_rows,
        metric_rows=metric_rows,
        top_limit=top_limit,
        db=db,
        tenant=tenant,
        entitlement=entitlement,
    )

    by_agent = _metrics_by_agent(usage_by_agent_rows, metric_rows, top_limit)

    heatmap_index = _heatmap_seed()
    for row in usage_heatmap_rows:
        key = (int(row["day_of_week"]), int(row["hour_utc"]))
        item = heatmap_index[key]
        item.requests = int(row["requests"])
        item.active_users = int(row["active_users"])
    for row in metric_rows["execution_activity"]:
        if row["dimension"] != "heatmap":
            continue
        key = (int(row["day_of_week"]), int(row["hour_utc"]))
        heatmap_index[key].tool_calls = int(row["tool_calls"])
        heatmap_index[key].sub_agent_calls = int(row["sub_agent_calls"])
    heatmap = [heatmap_index[(day, hour)] for day in range(7) for hour in range(24)]

    logger.info(
        f"Usage metrics served for tenant={tenant} range={range_}",
        event="usage.metrics.served",
        data={
            "tenant": tenant,
            "range": range_,
            "requests": totals.requests,
            "tool_calls": totals.tool_calls,
            "sub_agent_calls": totals.sub_agent_calls,
            "feedback_total": totals.feedback_total,
        },
    )

    comparison = None
    if previous_since is not None:
        previous = metric_rows["previous_headlines"]
        comparison = UsageMetricsComparison(
            previous_since=previous_since.isoformat(),
            previous_until=since.isoformat(),
            requests_percent_change=_percent_change(totals.requests, previous["requests"]),
            active_users_percent_change=_percent_change(totals.active_users, previous["active_users"]),
            conversations_percent_change=_percent_change(totals.conversations, previous["conversations"]),
            p95_request_duration_ms_percent_change=_percent_change(
                totals.p95_request_duration_ms, previous["p95_request_duration_ms"]
            ),
        )

    return UsageMetricsResponse(
        range=range_,
        comparison=comparison,
        since=since.isoformat().replace("+00:00", "Z"),
        totals=totals,
        by_day=by_day,
        by_model=by_model,
        by_tool=by_tool,
        by_sub_agent=by_sub_agent,
        by_user=by_user,
        by_agent=by_agent,
        heatmap=heatmap,
    )


def _request_metrics_query(summary_scope: LiteralString) -> ReportQuery:
    # GROUPING distinguishes the total even when a provider has a null dimension.
    # Keep it first so LIMIT applies only to the model breakdown.
    request_metrics_sql = usage_rows_query(
        f"""
        , request_groups AS (
            SELECT GROUPING(model_name) AS is_total, provider, model_name AS model,
                   COUNT(*) AS requests,
                   COUNT(*) FILTER (WHERE success = FALSE) AS failed_requests,
                   COALESCE(SUM(input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                   COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                   COUNT(*) FILTER (WHERE is_embedding) AS embedding_requests,
                   COALESCE(SUM(total_cost_usd) FILTER (WHERE is_embedding), 0) AS embedding_cost_usd,
                   AVG(duration_ms) AS avg_duration_ms,
                   percentile_cont(ARRAY[0.05, 0.50, 0.95]) WITHIN GROUP (ORDER BY duration_ms) AS percentiles
            FROM usage_rows
            GROUP BY GROUPING SETS ((), (provider, model_name))
        )
        , model_leaders AS (
            SELECT provider, model FROM request_groups WHERE is_total = 0
            ORDER BY requests DESC, model ASC, provider ASC
            LIMIT {USAGE_ENTITY_TREND_LIMIT}
        ),
        -- Aggregate before the null-safe leader join so it cannot rescan the
        -- full ledger once for each of the five selected models.
        {model_days_cte(summary_scope)}, model_history AS (
            SELECT days.provider, days.model, jsonb_object_agg(days.day, days.count) AS daily_counts
            FROM model_days days
            JOIN model_leaders leader ON days.provider IS NOT DISTINCT FROM leader.provider
                AND days.model IS NOT DISTINCT FROM leader.model
            GROUP BY days.provider, days.model
        )
        SELECT request_groups.*, percentiles[1] AS p5_duration_ms,
               percentiles[2] AS p50_duration_ms, percentiles[3] AS p95_duration_ms, model_history.daily_counts
        FROM request_groups
        LEFT JOIN model_history ON request_groups.is_total = 0
            AND request_groups.provider IS NOT DISTINCT FROM model_history.provider
            AND request_groups.model IS NOT DISTINCT FROM model_history.model
        ORDER BY is_total DESC, requests DESC, request_groups.model ASC, request_groups.provider ASC
        LIMIT (:top_limit + 1)
        """  # noqa: S608  # QRY-5[sql-builder]: only the module constant USAGE_ENTITY_TREND_LIMIT is interpolated
    )
    return request_metrics_sql


def _feedback_metrics_query() -> ReportQuery:
    feedback_totals_sql = report_query(
        """
        SELECT
            COUNT(*) FILTER (
                WHERE feedback IS NOT NULL
                  AND feedback_updated_at >= :history_since
            ) AS feedback_total,
            COUNT(*) FILTER (
                WHERE feedback = 'thumbs_up'
                  AND feedback_updated_at >= :history_since
            ) AS feedback_thumbs_up,
            COUNT(*) FILTER (
                WHERE feedback = 'thumbs_down'
                  AND feedback_updated_at >= :history_since
            ) AS feedback_thumbs_down,
            COUNT(*) FILTER (WHERE started_at >= :history_since) AS assistant_messages,
            COUNT(*) FILTER (
                WHERE started_at >= :history_since
                  AND feedback IS NOT NULL
            ) AS assistant_messages_with_feedback
        FROM conversation_parts
        WHERE part_type = 'agent_text'
          AND parent_call_id IS NULL
          AND (
              started_at >= :history_since
              OR feedback_updated_at >= :history_since
          )
        """
    )
    return feedback_totals_sql


def _tool_metrics_queries() -> tuple[ReportQuery, ReportQuery]:
    by_tool_sql = usage_entity_query(
        f"WITH {_tool_call_rows_cte()}",
        """
        SELECT
            tool_name,
            COUNT(*) AS calls,
            COALESCE(SUM(is_failed), 0) AS failed_calls,
            COALESCE(SUM(is_successful), 0) AS successful_calls,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p95_duration_ms,
            MAX(started_at) AS last_called_at
        FROM tool_call_rows
        GROUP BY 1
        """,
        source="conversation_parts",
        history_filter="src.part_type = 'tool_request' AND src.started_at >= :history_since",
        timestamp="src.started_at",
        identities={"tool_name": "COALESCE(NULLIF(src.tool_name, ''), 'Unknown')"},
        volume="calls",
    )
    sub_agent_name = "COALESCE(NULLIF({alias}.tool_name, ''), 'Unknown')"
    by_sub_agent_sql = usage_entity_query(
        f"WITH {_sub_agent_calls_cte()}, {_sub_agent_step_breakdown_ctes()}, {_sub_agent_tool_counts_cte()}",
        f"""
        SELECT
            {sub_agent_name.format(alias="sa")} AS sub_agent_name,
            COUNT(*) AS calls,
            COALESCE(SUM(sa.is_failed), 0) AS failed_calls,
            COALESCE(SUM(sa.is_successful), 0) AS successful_calls,
            AVG(sa.duration_ms) FILTER (WHERE sa.duration_ms IS NOT NULL) AS avg_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY sa.duration_ms)
                FILTER (WHERE sa.duration_ms IS NOT NULL) AS p95_duration_ms,
            AVG(ssb.reasoning_duration_ms)
                FILTER (WHERE ssb.reasoning_duration_ms IS NOT NULL) AS avg_reasoning_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY ssb.reasoning_duration_ms)
                FILTER (WHERE ssb.reasoning_duration_ms IS NOT NULL) AS p95_reasoning_duration_ms,
            AVG(ssb.response_duration_ms)
                FILTER (WHERE ssb.response_duration_ms IS NOT NULL) AS avg_response_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY ssb.response_duration_ms)
                FILTER (WHERE ssb.response_duration_ms IS NOT NULL) AS p95_response_duration_ms,
            AVG(ssb.nested_tool_duration_ms)
                FILTER (WHERE ssb.nested_tool_duration_ms IS NOT NULL) AS avg_nested_tool_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY ssb.nested_tool_duration_ms)
                FILTER (WHERE ssb.nested_tool_duration_ms IS NOT NULL) AS p95_nested_tool_duration_ms,
            AVG(stc.tool_calls::float) AS avg_tool_calls_per_call,
            MAX(sa.started_at) AS last_called_at
        FROM sub_agent_calls sa
        LEFT JOIN sub_agent_tool_counts stc ON stc.sub_agent_part_id = sa.id
        LEFT JOIN sub_agent_step_breakdown ssb ON ssb.sub_agent_part_id = sa.id
        GROUP BY 1
        """,  # noqa: S608  # QRY-5[literal-fragment]: sub_agent_name is the literal COALESCE template above, formatted with the fixed alias "sa"
        source="conversation_parts",
        history_filter="src.part_type = 'sub_agent_request' AND src.started_at >= :history_since",
        timestamp="src.started_at",
        identities={"sub_agent_name": sub_agent_name.format(alias="src")},
        volume="calls",
    )
    return by_tool_sql, by_sub_agent_sql


def _comparison_queries(*, include_comparison: bool, range_: RangeLiteral, since, tenant):
    comparison_queries: list[_UsageMetricQuerySpec] = []
    previous_since = since - timedelta(days=_RANGE_DAYS[range_]) if include_comparison and range_ != "all" else None
    if previous_since is not None:
        previous_headlines_sql = report_query(
            """
            WITH previous_usage AS (
                SELECT user_id, principal_type, duration_ms
                FROM llm_usage_events
                WHERE tenant_name = :tenant AND created_at >= :since AND created_at < :until
            )
            SELECT
                COUNT(*) AS requests,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (WHERE duration_ms IS NOT NULL) AS p95_request_duration_ms,
                (SELECT COUNT(DISTINCT user_id) FROM (
                    SELECT user_id FROM previous_usage
                    WHERE user_id IS NOT NULL AND principal_type = 'human'
                    UNION ALL
                    SELECT owner_user_id FROM conversations
                    WHERE owner_user_id IS NOT NULL
                      AND created_at >= :history_since AND created_at < :history_until
                ) active_user_rows) AS active_users,
                (SELECT COUNT(*) FROM conversations
                 WHERE created_at >= :history_since AND created_at < :history_until) AS conversations
            FROM previous_usage
            """
        )
        comparison_queries.append(
            (
                "previous_headlines",
                previous_headlines_sql,
                {
                    "tenant": tenant,
                    "since": previous_since,
                    "until": since,
                    "history_since": _history_since(previous_since),
                    "history_until": _history_since(since),
                },
                "one",
            )
        )
    return previous_since, comparison_queries


async def _load_usage_metrics(
    *, tenant, since, top_limit: int, entitlement, context, include_comparison: bool, range_: RangeLiteral
):
    params = {"tenant": tenant, "since": since, "history_since": _history_since(since), "top_limit": top_limit}
    summary_scope, _ = reporting_scope_predicate(entitlement, context)
    request_metrics_sql = _request_metrics_query(summary_scope)
    feedback_totals_sql = _feedback_metrics_query()
    usage_by_day_sql = duration_breakdown("total", summary_scope)
    active_users_by_day_sql = active_users_by_day(summary_scope)
    sub_agents_by_day_sql = report_query(
        f"""
        WITH {_sub_agent_calls_cte()},
{_sub_agent_tool_counts_cte()}
        SELECT
            to_char(date_trunc('day', sa.started_at), 'YYYY-MM-DD') AS day,
            COUNT(*) AS sub_agent_calls,
            COALESCE(SUM(sa.is_failed), 0) AS failed_sub_agent_calls,
            AVG(sa.duration_ms) FILTER (WHERE sa.duration_ms IS NOT NULL) AS avg_sub_agent_duration_ms,
            AVG(stc.tool_calls::float) AS avg_tool_calls_per_sub_agent_call
        FROM sub_agent_calls sa
        LEFT JOIN sub_agent_tool_counts stc ON stc.sub_agent_part_id = sa.id
        GROUP BY 1
        ORDER BY 1 ASC
        """  # noqa: S608  # QRY-5[sql-builder]: only the fixed _sub_agent_calls_cte()/_sub_agent_tool_counts_cte() CTE texts are interpolated
    )
    by_tool_sql, by_sub_agent_sql = _tool_metrics_queries()
    usage_by_user_sql = duration_breakdown("user", summary_scope)
    usage_by_agent_sql = duration_breakdown("agent", summary_scope)
    usage_heatmap_sql = usage_rows_query(
        """
        , hour_users AS (
            SELECT EXTRACT(DOW FROM created_at AT TIME ZONE 'UTC')::int AS day_of_week,
                   EXTRACT(HOUR FROM created_at AT TIME ZONE 'UTC')::int AS hour_utc,
                   user_id, principal_type, COUNT(*) AS requests
            FROM usage_rows
            GROUP BY 1, 2, user_id, principal_type
        )
        SELECT
            day_of_week, hour_utc, SUM(requests) AS requests,
            COUNT(DISTINCT user_id) FILTER (
                WHERE user_id IS NOT NULL
                  AND principal_type = 'human'
            ) AS active_users
        FROM hour_users
        GROUP BY 1, 2
        """
    )
    previous_since, comparison_queries = _comparison_queries(
        include_comparison=include_comparison, range_=range_, since=since, tenant=tenant
    )

    db = await get_database()
    try:
        metric_rows = await _execute_usage_metric_query_batch(
            db,
            scope_usage_metrics_queries(
                [
                    ("request_metrics", request_metrics_sql, params, "all"),
                    *((name, sql, params, "one") for name, sql in _usage_operational_total_queries().items()),
                    ("execution_activity", EXECUTION_ACTIVITY, params, "all"),
                    ("feedback_totals", feedback_totals_sql, params, "one"),
                    ("usage_by_day", usage_by_day_sql, params, "all"),
                    ("conversation_breakdowns", CONVERSATION_BREAKDOWNS, params, "all"),
                    ("active_users_by_day", active_users_by_day_sql, params, "all"),
                    ("sub_agents_by_day", sub_agents_by_day_sql, params, "all"),
                    ("feedback_breakdowns", FEEDBACK_BREAKDOWNS, params, "all"),
                    ("by_tool", by_tool_sql, params, "all"),
                    ("by_sub_agent", by_sub_agent_sql, params, "all"),
                    ("usage_by_user", usage_by_user_sql, params, "all"),
                    ("usage_by_agent", usage_by_agent_sql, params, "all"),
                    ("usage_heatmap", usage_heatmap_sql, params, "all"),
                    *comparison_queries,
                ],
                entitlement,
                context,
            ),
        )
    except DatabaseBusyError:
        raise
    except RuntimeError as exc:
        logger.error(
            "Failed to load usage metrics",
            event="usage_metrics_query_batch_failed",
            data={"error": str(exc)},
        )
        raise ApiError(500, ErrorCode.USAGE_METRICS_FAILED, "Failed to load usage metrics") from exc
    return metric_rows, previous_since, db


def _metrics_totals(
    *, usage_totals_row, conversation_activity_row, tool_totals_row, latency_totals_row, feedback_totals_row
) -> UsageMetricsTotals:
    requests = int(usage_totals_row["requests"])
    failed_requests = int(usage_totals_row["failed_requests"])
    input_tokens = int(usage_totals_row["input_tokens"])
    output_tokens = int(usage_totals_row["output_tokens"])
    cached_tokens = int(usage_totals_row["cached_tokens"])
    cache_write_tokens = int(usage_totals_row["cache_write_tokens"])
    total_tokens = input_tokens + output_tokens
    embedding_requests = int(usage_totals_row["embedding_requests"])
    embedding_cost_usd = _money(usage_totals_row["embedding_cost_usd"])
    active_users = int(conversation_activity_row["active_users"])
    tool_calls = int(tool_totals_row["tool_calls"])
    failed_tool_calls = int(tool_totals_row["failed_tool_calls"])
    successful_tool_calls = int(tool_totals_row["successful_tool_calls"])
    sub_agent_calls = int(latency_totals_row["sub_agent_calls"])
    failed_sub_agent_calls = int(latency_totals_row["failed_sub_agent_calls"])
    successful_sub_agent_calls = int(latency_totals_row["successful_sub_agent_calls"])
    feedback_total = int(feedback_totals_row["feedback_total"])
    feedback_thumbs_up = int(feedback_totals_row["feedback_thumbs_up"])
    feedback_thumbs_down = int(feedback_totals_row["feedback_thumbs_down"])
    assistant_messages = int(feedback_totals_row["assistant_messages"])
    assistant_messages_with_feedback = int(feedback_totals_row["assistant_messages_with_feedback"])
    totals = UsageMetricsTotals(
        requests=requests,
        failed_requests=failed_requests,
        success_rate=_safe_percent(requests - failed_requests, requests),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        **_cache_usage_fields(input_tokens, cached_tokens, cache_write_tokens),
        total_tokens=total_tokens,
        embedding_requests=embedding_requests,
        embedding_cost_usd=embedding_cost_usd,
        active_users=active_users,
        conversations=int(conversation_activity_row["conversations"]),
        tool_calls=tool_calls,
        failed_tool_calls=failed_tool_calls,
        tool_success_rate=_execution_success_rate(successful_tool_calls, failed_tool_calls),
        sub_agent_calls=sub_agent_calls,
        failed_sub_agent_calls=failed_sub_agent_calls,
        sub_agent_success_rate=_execution_success_rate(successful_sub_agent_calls, failed_sub_agent_calls),
        feedback_total=feedback_total,
        feedback_thumbs_up=feedback_thumbs_up,
        feedback_thumbs_down=feedback_thumbs_down,
        feedback_positive_rate=_safe_percent(feedback_thumbs_up, feedback_total),
        feedback_coverage=_safe_percent(assistant_messages_with_feedback, assistant_messages),
        assistant_messages=assistant_messages,
        avg_request_duration_ms=_optional_float(usage_totals_row["avg_duration_ms"]),
        p50_request_duration_ms=_optional_float(usage_totals_row["p50_duration_ms"]),
        p95_request_duration_ms=_optional_float(usage_totals_row["p95_duration_ms"]),
        avg_tool_duration_ms=_optional_float(tool_totals_row["avg_tool_duration_ms"]),
        p50_tool_duration_ms=_optional_float(tool_totals_row["p50_tool_duration_ms"]),
        p95_tool_duration_ms=_optional_float(tool_totals_row["p95_tool_duration_ms"]),
        avg_main_agent_run_duration_ms=_optional_float(latency_totals_row["avg_main_agent_run_duration_ms"]),
        p95_main_agent_run_duration_ms=_optional_float(latency_totals_row["p95_main_agent_run_duration_ms"]),
        avg_main_agent_reasoning_duration_ms=_optional_float(
            latency_totals_row["avg_main_agent_reasoning_duration_ms"]
        ),
        p95_main_agent_reasoning_duration_ms=_optional_float(
            latency_totals_row["p95_main_agent_reasoning_duration_ms"]
        ),
        avg_main_agent_response_duration_ms=_optional_float(latency_totals_row["avg_main_agent_response_duration_ms"]),
        p95_main_agent_response_duration_ms=_optional_float(latency_totals_row["p95_main_agent_response_duration_ms"]),
        avg_main_agent_direct_tool_duration_ms=_optional_float(
            latency_totals_row["avg_main_agent_direct_tool_duration_ms"]
        ),
        p95_main_agent_direct_tool_duration_ms=_optional_float(
            latency_totals_row["p95_main_agent_direct_tool_duration_ms"]
        ),
        avg_main_agent_sub_agent_duration_ms=_optional_float(
            latency_totals_row["avg_main_agent_sub_agent_duration_ms"]
        ),
        p95_main_agent_sub_agent_duration_ms=_optional_float(
            latency_totals_row["p95_main_agent_sub_agent_duration_ms"]
        ),
        avg_sub_agent_duration_ms=_optional_float(latency_totals_row["avg_sub_agent_duration_ms"]),
        p50_sub_agent_duration_ms=_optional_float(latency_totals_row["p50_sub_agent_duration_ms"]),
        p95_sub_agent_duration_ms=_optional_float(latency_totals_row["p95_sub_agent_duration_ms"]),
        avg_sub_agent_reasoning_duration_ms=_optional_float(latency_totals_row["avg_sub_agent_reasoning_duration_ms"]),
        p95_sub_agent_reasoning_duration_ms=_optional_float(latency_totals_row["p95_sub_agent_reasoning_duration_ms"]),
        avg_sub_agent_response_duration_ms=_optional_float(latency_totals_row["avg_sub_agent_response_duration_ms"]),
        p95_sub_agent_response_duration_ms=_optional_float(latency_totals_row["p95_sub_agent_response_duration_ms"]),
        avg_sub_agent_nested_tool_duration_ms=_optional_float(
            latency_totals_row["avg_sub_agent_nested_tool_duration_ms"]
        ),
        p95_sub_agent_nested_tool_duration_ms=_optional_float(
            latency_totals_row["p95_sub_agent_nested_tool_duration_ms"]
        ),
        avg_tool_calls_per_sub_agent_call=_optional_float(latency_totals_row["avg_tool_calls_per_sub_agent_call"]),
        avg_tokens_per_request=(total_tokens / requests) if requests > 0 else None,
        requests_per_active_user=(requests / active_users) if active_users > 0 else None,
    )
    return totals


def _daily_metrics(
    *, range_: RangeLiteral, now, usage_by_day_rows, metric_rows, active_users_by_day_rows, sub_agents_by_day_rows
) -> list[UsageMetricsByDay]:
    by_day_index = {row.date: row for row in _empty_metrics_by_day(range_, now)}
    for row in usage_by_day_rows:
        day = row["day"]
        by_day_index[day] = UsageMetricsByDay(
            date=day,
            requests=int(row["requests"]),
            failed_requests=int(row["failed_requests"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            total_tokens=int(row["input_tokens"]) + int(row["output_tokens"]),
            avg_request_duration_ms=_optional_float(row["avg_request_duration_ms"]),
        )
    for row in metric_rows["conversation_breakdowns"]:
        if row["dimension"] != "day":
            continue
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.conversations = int(row["conversations"])
    for row in active_users_by_day_rows:
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.active_users = int(row["active_users"])
    for row in metric_rows["execution_activity"]:
        if row["dimension"] != "day":
            continue
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.tool_calls = int(row["tool_calls"])
        item.failed_tool_calls = int(row["failed_tool_calls"])
    for row in sub_agents_by_day_rows:
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.sub_agent_calls = int(row["sub_agent_calls"])
        item.failed_sub_agent_calls = int(row["failed_sub_agent_calls"])
        item.avg_sub_agent_duration_ms = _optional_float(row["avg_sub_agent_duration_ms"])
        item.avg_tool_calls_per_sub_agent_call = _optional_float(row["avg_tool_calls_per_sub_agent_call"])
    for row in metric_rows["feedback_breakdowns"]:
        if row["dimension"] != "day":
            continue
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.feedback_thumbs_up = int(row["feedback_thumbs_up"])
        item.feedback_thumbs_down = int(row["feedback_thumbs_down"])
    by_day = sorted(by_day_index.values(), key=lambda item: item.date)
    return by_day


def _metrics_breakdowns(by_model_rows, by_tool_rows, by_sub_agent_rows):
    by_model = [
        UsageMetricsByModel(
            daily_counts=row["daily_counts"],
            provider=row["provider"],
            model=row["model"],
            requests=int(row["requests"]),
            failed_requests=int(row["failed_requests"]),
            success_rate=_safe_percent(int(row["requests"]) - int(row["failed_requests"]), int(row["requests"])),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            **_cache_usage_row_fields(row),
            total_tokens=int(row["input_tokens"]) + int(row["output_tokens"]),
            avg_duration_ms=_optional_float(row["avg_duration_ms"]),
            p5_duration_ms=_optional_float(row["p5_duration_ms"]),
            p50_duration_ms=_optional_float(row["p50_duration_ms"]),
            p95_duration_ms=_optional_float(row["p95_duration_ms"]),
        )
        for row in by_model_rows
    ]
    by_tool = [
        UsageMetricsByTool(
            daily_counts=row["daily_counts"],
            tool_name=row["tool_name"],
            calls=int(row["calls"]),
            failed_calls=int(row["failed_calls"]),
            success_rate=_execution_success_rate(
                int(row["successful_calls"]),
                int(row["failed_calls"]),
            ),
            avg_duration_ms=_optional_float(row["avg_duration_ms"]),
            p95_duration_ms=_optional_float(row["p95_duration_ms"]),
            last_called_at=_iso_z(row["last_called_at"]),
        )
        for row in by_tool_rows
    ]
    by_sub_agent = [
        UsageMetricsBySubAgent(
            daily_counts=row["daily_counts"],
            sub_agent_name=row["sub_agent_name"],
            calls=int(row["calls"]),
            failed_calls=int(row["failed_calls"]),
            success_rate=_execution_success_rate(
                int(row["successful_calls"]),
                int(row["failed_calls"]),
            ),
            avg_duration_ms=_optional_float(row["avg_duration_ms"]),
            p95_duration_ms=_optional_float(row["p95_duration_ms"]),
            avg_reasoning_duration_ms=_optional_float(row["avg_reasoning_duration_ms"]),
            p95_reasoning_duration_ms=_optional_float(row["p95_reasoning_duration_ms"]),
            avg_response_duration_ms=_optional_float(row["avg_response_duration_ms"]),
            p95_response_duration_ms=_optional_float(row["p95_response_duration_ms"]),
            avg_nested_tool_duration_ms=_optional_float(row["avg_nested_tool_duration_ms"]),
            p95_nested_tool_duration_ms=_optional_float(row["p95_nested_tool_duration_ms"]),
            avg_tool_calls_per_call=_optional_float(row["avg_tool_calls_per_call"]),
            last_called_at=_iso_z(row["last_called_at"]),
        )
        for row in by_sub_agent_rows
    ]
    return by_model, by_tool, by_sub_agent


async def _metrics_by_user(
    *, usage_by_user_rows, metric_rows, top_limit: int, db, tenant, entitlement
) -> list[UsageMetricsByUser]:
    by_user_index: dict[str, UsageMetricsByUser] = {}

    def user_metrics_key(user_id: str | None, principal_type: str) -> str:
        return f"user:{user_id}" if user_id else f"principal:{principal_type or 'unknown'}"

    def get_user_metrics(user_id: str | None, principal_type: str = "human") -> UsageMetricsByUser:
        key = user_metrics_key(user_id, principal_type)
        item = by_user_index.get(key)
        if item is None:
            item = UsageMetricsByUser(user_id=user_id, principal_type=principal_type)
            by_user_index[key] = item
        return item

    for row in usage_by_user_rows:
        user_id = _usage_user_id(row["user_id"])
        principal_type = row["principal_type"] or "unknown"
        by_user_index[user_metrics_key(user_id, principal_type)] = UsageMetricsByUser(
            user_id=user_id,
            principal_type=principal_type,
            requests=int(row["requests"]),
            failed_requests=int(row["failed_requests"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            total_tokens=int(row["input_tokens"]) + int(row["output_tokens"]),
            avg_request_duration_ms=_optional_float(row["avg_request_duration_ms"]),
        )
    for row in metric_rows["conversation_breakdowns"]:
        if row["dimension"] != "user":
            continue
        user_id = _usage_user_id(row["user_id"])
        item = get_user_metrics(user_id)
        item.conversations = int(row["conversations"])
    for row in metric_rows["execution_activity"]:
        if row["dimension"] != "user":
            continue
        user_id = _usage_user_id(row["user_id"])
        item = get_user_metrics(user_id)
        item.tool_calls = int(row["tool_calls"])
        item.failed_tool_calls = int(row["failed_tool_calls"])
        item.sub_agent_calls = int(row["sub_agent_calls"])
        item.failed_sub_agent_calls = int(row["failed_sub_agent_calls"])
    for row in metric_rows["feedback_breakdowns"]:
        if row["dimension"] != "user":
            continue
        user_id = _usage_user_id(row["user_id"])
        item = get_user_metrics(user_id)
        item.feedback_thumbs_up = int(row["feedback_thumbs_up"])
        item.feedback_thumbs_down = int(row["feedback_thumbs_down"])
    by_user = sorted(
        by_user_index.values(),
        key=lambda item: (
            -(item.requests + item.conversations + item.tool_calls + item.sub_agent_calls),
            item.user_id or "",
        ),
    )[:top_limit]

    principal_ids = [row.user_id for row in by_user if row.user_id is not None]
    profiles: dict[str, PrincipalDisplay] = {}
    if principal_ids:
        async with _usage_metric_query_gate(db), session_scope(db, None) as profile_session:
            profiles = await load_principal_displays(
                profile_session,
                tenant_name=tenant,
                principal_ids=principal_ids,
                partition_keys=None if entitlement.mode == "all" else entitlement.conversation_scope_partition_keys,
            )
            profiles.update(
                await load_channel_principal_displays(
                    profile_session, sources=_CHANNEL_REPORTING_SOURCES, tenant=tenant, principal_ids=principal_ids
                )
            )
    for item in by_user:
        profile = profiles.get(item.user_id) if item.user_id is not None else None
        if profile is None:
            continue
        if not item.requests and profile.kind != "unknown":
            # Activity-only rows have no recorded usage kind; their canonical ID is authoritative.
            item.principal_type = profile.kind
        if profile.kind == item.principal_type:
            item.principal = profile
    return by_user


def _metrics_by_agent(usage_by_agent_rows, metric_rows, top_limit: int) -> list[UsageMetricsByAgent]:
    by_agent_index: dict[str, UsageMetricsByAgent] = {}

    def agent_metrics_key(agent_id: object, agent_name: object) -> str:
        if agent_id is not None:
            return f"agent:{agent_id}"
        return f"name:{agent_name or 'unattributed'}"

    def get_agent_metrics(agent_id: object, agent_name: object) -> UsageMetricsByAgent:
        key = agent_metrics_key(agent_id, agent_name)
        item = by_agent_index.get(key)
        if item is None:
            item = UsageMetricsByAgent(
                agent_id=str(agent_id) if agent_id is not None else None,
                agent_name=str(agent_name) if agent_name is not None else None,
            )
            by_agent_index[key] = item
        elif not item.agent_name and agent_name is not None:
            item.agent_name = str(agent_name)
        return item

    for row in usage_by_agent_rows:
        item = get_agent_metrics(row["agent_id"], row["agent_name"])
        item.requests = int(row["requests"])
        item.failed_requests = int(row["failed_requests"])
        item.input_tokens = int(row["input_tokens"])
        item.output_tokens = int(row["output_tokens"])
        item.total_tokens = int(row["input_tokens"]) + int(row["output_tokens"])
        item.avg_request_duration_ms = _optional_float(row["avg_request_duration_ms"])
    for row in metric_rows["conversation_breakdowns"]:
        if row["dimension"] != "agent":
            continue
        item = get_agent_metrics(row["agent_id"], row["agent_name"])
        item.conversations = int(row["conversations"])
    for row in metric_rows["execution_activity"]:
        if row["dimension"] != "agent":
            continue
        item = get_agent_metrics(row["agent_id"], row["agent_name"])
        item.tool_calls = int(row["tool_calls"])
        item.failed_tool_calls = int(row["failed_tool_calls"])
        item.sub_agent_calls = int(row["sub_agent_calls"])
        item.failed_sub_agent_calls = int(row["failed_sub_agent_calls"])
    for row in metric_rows["feedback_breakdowns"]:
        if row["dimension"] != "agent":
            continue
        item = get_agent_metrics(row["agent_id"], row["agent_name"])
        item.feedback_thumbs_up = int(row["feedback_thumbs_up"])
        item.feedback_thumbs_down = int(row["feedback_thumbs_down"])
    by_agent = sorted(
        by_agent_index.values(),
        key=lambda item: (
            -(item.requests + item.conversations + item.tool_calls + item.sub_agent_calls),
            item.agent_name or item.agent_id or "",
        ),
    )[:top_limit]
    return by_agent


@router.get("/latency-stages", response_model=UsageLatencyStagesResponse)
async def get_usage_latency_stages(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Aggregate durable per-turn latency stage summaries from execution metrics."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage metrics.")
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)
    db = await get_database()
    sql = report_query(
        """
        WITH stage_rows AS (
            SELECT
                stage.key AS stage,
                (stage.value::text)::double precision AS duration_ms
            FROM execution_metrics em
            CROSS JOIN LATERAL jsonb_each(
                CASE
                    WHEN jsonb_typeof(em.custom_metrics::jsonb -> 'latency_stages_ms') = 'object'
                    THEN em.custom_metrics::jsonb -> 'latency_stages_ms'
                    ELSE '{}'::jsonb
                END
            ) AS stage(key, value)
            WHERE em.timestamp >= :since
              AND em.execution_type = 'agent'
              AND jsonb_typeof(stage.value) = 'number'
        )
        SELECT
            stage,
            COUNT(*) AS samples,
            AVG(duration_ms) AS avg_duration_ms,
            percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms) AS p50_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_duration_ms
        FROM stage_rows
        GROUP BY stage
        ORDER BY stage
        """
    )
    try:
        rows = await _read_usage_latency_stages(db, sql, _history_since(since))
    except DatabaseBusyError:
        # Admission saturation keeps its retryable 503 database_busy response.
        raise
    except (RuntimeError, DatabaseError) as exc:
        logger.error(
            f"Failed to load usage latency stages: {type(exc).__name__}",
            event="usage_latency_stages_query_failed",
            data={"range": range_},
        )
        raise ApiError(500, ErrorCode.USAGE_LATENCY_FAILED, "Failed to load usage latency stages") from exc

    return UsageLatencyStagesResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        stages=[
            UsageLatencyStageMetric(
                stage=row["stage"],
                samples=int(row["samples"]),
                avg_duration_ms=_optional_float(row["avg_duration_ms"]),
                p50_duration_ms=_optional_float(row["p50_duration_ms"]),
                p95_duration_ms=_optional_float(row["p95_duration_ms"]),
            )
            for row in rows
        ],
    )


@router.get("/prompt-composition", response_model=PromptCompositionResponse)
@_bounded_reporting_read
async def get_prompt_composition(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    range_: Annotated[RangeLiteral, Query(alias="range")] = "7d",
) -> PromptCompositionResponse:
    """Snapshot estimates and their coverage, separate from authoritative provider input counts."""

    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for prompt composition."
    )
    context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    entitlement = await _reporting_entitlement(current_user, context)
    predicate, params = reporting_scope_predicate(entitlement, context)
    now = datetime.now(timezone.utc)
    db = await get_database()
    async with _usage_metric_query_gate(db), session_scope(db, None) as session:
        rows = await fetch_report_rows(
            session,
            prompt_composition_query(predicate),
            {"tenant": current_user.tenant_name, "since": _resolve_since(range_, now), "until": now, **params},
            "all",
        )
    return PromptCompositionResponse(range=range_, by_day=[PromptCompositionDay(**row) for row in rows])
