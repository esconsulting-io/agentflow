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
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
import hashlib
import io
from itertools import islice
import json
from typing import Annotated, Any, Literal, ParamSpec, TypeVar
import uuid
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, field_validator
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints.budget import (
    BudgetSubjectResponse,
    _enabled_guardrails,
    _reporting_entitlement,
)
from app.endpoints.decimal_response import (
    DecimalCompatibilityResponse,
    ExactDecimal,
    LegacyDecimal,
    canonical_decimal,
)
from app.endpoints.download_headers import download_responses
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.scope_selection import resolve_scoped_budget_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import (
    USAGE_METRICS_DEADLINE_SECONDS,
    USAGE_METRICS_SHARED_GATE,
)
from framework.billing.scoped_usage_metrics import EXECUTION_ACTIVITY, FEEDBACK_BREAKDOWNS, scope_usage_metrics_queries
from framework.billing.usage_cache_metrics import (
    RANGE_DAYS as _RANGE_DAYS,
    CacheUsageFields,
    UsageRange as RangeLiteral,
    cache_usage_fields as _cache_usage_fields,
    usage_since as _resolve_since,
)
from framework.billing.usage_rows import USAGE_ROWS_CTE as _USAGE_ROWS_CTE, usage_rows_cte
from framework.budget.effective_policy import resolve_effective_budget_policy
from framework.budget.policy_store import BudgetPolicyNotProvisionedError, get_active_budget_policy_in_session
from framework.budget.principals import has_individual_budget, is_chat_bot_principal
from framework.budget.providers import tenant_budget_context
from framework.budget.user_admission import user_caps_in_session
from framework.database import PostgreSQLDatabase
from framework.database.connection import get_database
from framework.database.errors import DatabaseBusyError
from framework.database.tenant_registry import sessions_are_admission_leases
from framework.identity.channel_reporting import load_channel_principal_displays
from framework.identity.display import PrincipalDisplay, load_principal_displays
from framework.logging.enhanced_logger import get_logger
from framework.observability.tracing import start_span
from framework.services.execution_contract import (
    EXECUTION_RESPONSE_PART_ID_SUFFIX,
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_QUESTION_TIMEOUT,
)
from framework.services.usage_reporting import agent_usage_select
from framework.slack.reporting import SLACK_REPORTING_SOURCE
from framework.teams.reporting import TEAMS_REPORTING_SOURCE

logger = get_logger()

_CHANNEL_REPORTING_SOURCES = (SLACK_REPORTING_SOURCE, TEAMS_REPORTING_SOURCE)

router = APIRouter(prefix="/admin/usage", tags=["admin-usage"])

_USAGE_ENTITY_TREND_LIMIT = 5
_USAGE_METRICS_QUERY_CONCURRENCY = 2
_USAGE_METRICS_QUERIES_PER_SESSION = 2
# Opt-in (USAGE_METRICS_SHARED_GATE) for unmanaged pools. Off keeps one gate per
# report there: a report never waits for another report's queries. Admission-
# leased databases always share the gate (see _execute_usage_metric_query_batch).
_USAGE_METRICS_SHARED_GATE: bool = USAGE_METRICS_SHARED_GATE
# The database object owns one tenant pool in this process. Weak keys release
# the shared reporting gate when the tenant registry evicts that database instance.
_usage_metric_query_gates: WeakKeyDictionary[PostgreSQLDatabase, asyncio.Semaphore] = WeakKeyDictionary()
_interactive_usage_metric_query_gates: WeakKeyDictionary[PostgreSQLDatabase, asyncio.Semaphore] = WeakKeyDictionary()
_active_usage_metric_deadline: ContextVar[asyncio.Timeout | None] = ContextVar("usage_metric_deadline", default=None)
_UsageMetricQueryMode = Literal["one", "all"]
_UsageMetricQuerySpec = tuple[str, sa.TextClause, dict[str, object], _UsageMetricQueryMode]
_REPORTING_DEADLINE_SECONDS = 15
# Opt-in (USAGE_METRICS_DEADLINE_SECONDS). None keeps the metrics report free of
# a deadline: it completes however long its queries or a shared gate take.
_USAGE_METRICS_DEADLINE_SECONDS: float | None = USAGE_METRICS_DEADLINE_SECONDS
_ReportingParams = ParamSpec("_ReportingParams")
_ReportingResult = TypeVar("_ReportingResult")


@dataclass
class _UsageStageRead:
    task: asyncio.Task[dict[str, Any]]
    waiters: int = 0


_usage_stage_reads: WeakKeyDictionary[PostgreSQLDatabase, dict[datetime, _UsageStageRead]] = WeakKeyDictionary()


async def _read_usage_latency_stages(db: PostgreSQLDatabase, sql: sa.TextClause, since: datetime) -> Any:
    """Share only unfinished equal reads; completed results are never cached."""
    reads = _usage_stage_reads.setdefault(db, {})
    read = reads.get(since)
    if read is None or read.task.done() or read.task.cancelling():
        read = _UsageStageRead(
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
            async with asyncio.timeout(_REPORTING_DEADLINE_SECONDS):
                return await read(*args, **kwargs)
        except TimeoutError as exc:
            logger.warning(
                "Cost reporting read timed out", event="usage.reporting.timeout", data={"read": read.__name__}
            )
            raise HTTPException(
                status_code=504,
                detail="Cost reporting is taking too long. Please retry.",
                headers={"Retry-After": "30"},
            ) from exc

    return bounded


def _usage_query(select_sql: str) -> sa.TextClause:
    return sa.text(f"{_USAGE_ROWS_CTE}\n{select_sql}")


def _usage_summary_query(queries: Mapping[str, str], *, scope_sql: str = "") -> sa.TextClause:
    """One snapshot: daily/hourly buckets plus a bounded canonical ledger tail."""
    from framework.billing.usage_summary import reporting_windows_cte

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
        ) {query}"""  # noqa: S608  # QRY-5: dimension/since come from the fixed `dimensions` map and literal bind names in this loop
        sections.append(f"(SELECT COALESCE(json_agg(section), '[]'::json)::text FROM ({scoped}) section) AS {name}")  # noqa: S608  # QRY-5: section alias `name` is a key of the caller's fixed `queries` map
    return sa.text(windows + "SELECT " + ", ".join(sections))


@asynccontextmanager
async def _usage_metric_deadline() -> AsyncIterator[None]:
    # A report owns one deadline across aggregation and principal enrichment.
    # Standalone query batches (including latency stages) own their own budget.
    if _active_usage_metric_deadline.get() is not None:
        yield
        return
    try:
        async with asyncio.timeout(_USAGE_METRICS_DEADLINE_SECONDS) as deadline:
            token = _active_usage_metric_deadline.set(deadline)
            try:
                yield
            finally:
                _active_usage_metric_deadline.reset(token)
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        logger.warning("Usage metrics read timed out", event="usage.metrics.timeout")
        raise HTTPException(
            status_code=504,
            detail="Usage reporting is taking too long. Please retry.",
            headers={"Retry-After": "30"},
        ) from exc


def _bounded_usage_metric_read(
    read: Callable[_ReportingParams, Awaitable[_ReportingResult]],
) -> Callable[_ReportingParams, Awaitable[_ReportingResult]]:
    @wraps(read)
    async def bounded(*args: _ReportingParams.args, **kwargs: _ReportingParams.kwargs) -> _ReportingResult:
        async with _usage_metric_deadline():
            return await read(*args, **kwargs)

    return bounded


def _usage_metric_query_gate(db: PostgreSQLDatabase, *, interactive: bool = False) -> asyncio.Semaphore:
    # Managed pools share two reporting leases per database. Acquire this gate
    # before session admission so overlapping reports queue without exhausting
    # tenant capacity. Unmanaged pools retain a per-report gate unless opted in.
    # Two readers outperformed four on a million-event report by reducing I/O
    # and sort contention, while leaving capacity for foreground requests.
    # One separate interactive lease keeps drill-ins out of the bulk queue.
    concurrency = 1 if interactive else _USAGE_METRICS_QUERY_CONCURRENCY
    if _USAGE_METRICS_SHARED_GATE or sessions_are_admission_leases(db):
        gates = _interactive_usage_metric_query_gates if interactive else _usage_metric_query_gates
        semaphore = gates.get(db)
        if semaphore is None:
            semaphore = asyncio.Semaphore(concurrency)
            gates[db] = semaphore
        return semaphore
    return asyncio.Semaphore(concurrency)


async def _execute_usage_metric_query_batch(
    db: PostgreSQLDatabase,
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
                async with semaphore, db.async_session_factory() as session:
                    for name, statement, query_params, mode in bundle:
                        try:
                            with (
                                start_span("usage.metrics.query", resource=name),
                                start_span("usage.metrics.execute", resource=name),
                            ):
                                rows = (await session.execute(statement, query_params)).mappings()
                                results[name] = rows.one() if mode == "one" else rows.all()
                        except SQLAlchemyError as exc:
                            raise RuntimeError(f"Usage metric query {name!r} failed") from exc
        return results

    tasks = [asyncio.create_task(_execute_worker()) for _ in range(min(len(specs), _USAGE_METRICS_QUERY_CONCURRENCY))]
    try:
        # A configured deadline includes reporting-gate and connection-pool
        # waits in the same budget. Without one (the default) the batch waits
        # for its turn: every gate slot is released after one bounded bundle
        # and a worker never holds a slot while waiting for another.
        async with _usage_metric_deadline():
            return {name: rows for result in await asyncio.gather(*tasks) for name, rows in result.items()}
    finally:
        # Drain cleanup on failure, deadline, or caller cancellation before
        # returning; no query task may retain a session after its batch exits.
        for task in tasks:
            # gather already cancels children when its caller is cancelled.
            # A second cancel can interrupt asyncpg's connection cleanup.
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _usage_entity_query(
    with_sql: str,
    rollup_sql: str,
    *,
    source: str,
    history_filter: str,
    timestamp: str,
    identities: Mapping[str, str],
    volume: str,
) -> sa.TextClause:
    """Read sparse counts from the same scoped events without materializing detailed rows."""
    keys = ", ".join(identities)
    order = f"{volume} DESC, {keys}"
    selected_keys = ", ".join(f"leader.{key}" for key in identities)
    source_match = " AND ".join(f"{column} = leader.{key}" for key, column in identities.items())
    return sa.text(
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
            LIMIT {_USAGE_ENTITY_TREND_LIMIT}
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
        """  # noqa: S608  # QRY-5: with_sql/rollup_sql/source/timestamp/identities/volume are literal SQL passed by the two in-module callers
    )


def _usage_user_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"usage user_id must be str or None, got {type(value).__name__}")
    if not value or not value.strip():
        return None
    return value


def _user_budget_lookup_id(user_id: str | None) -> str | None:
    if user_id is None or user_id != user_id.strip():
        return None
    return user_id


class UsageTotals(DecimalCompatibilityResponse):
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    reasoning_tokens: int = 0
    total_tokens: int = 0
    requests: int = 0
    failed_requests: int = 0
    embedding_requests: int = 0
    embedding_cost_usd: LegacyDecimal = Decimal(0)
    embedding_cost_usd_exact: ExactDecimal = Decimal(0)


class UsageBudget(DecimalCompatibilityResponse):
    tenant_cap_usd: LegacyDecimal
    tenant_cap_usd_exact: ExactDecimal
    recorded_monthly_cost_usd: LegacyDecimal = Decimal(0)
    recorded_monthly_cost_usd_exact: ExactDecimal = Decimal(0)
    remaining_usd: LegacyDecimal
    remaining_usd_exact: ExactDecimal
    percent_used: float


class UsageByDay(DecimalCompatibilityResponse):
    date: str = Field(..., description="YYYY-MM-DD in UTC")
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0


class UsageByModel(DecimalCompatibilityResponse):
    provider: str
    model: str
    is_embedding: bool = False
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    requests: int = 0


class UsageByDayModel(UsageByModel):
    date: str = Field(..., description="YYYY-MM-DD in UTC")


class UsageByUser(DecimalCompatibilityResponse):
    user_id: str | None
    principal_type: str
    principal: PrincipalDisplay | None = None
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    requests: int = 0
    budget_editable: bool = False
    user_cap_usd: LegacyDecimal | None = None
    user_cap_usd_exact: ExactDecimal | None = None
    tenant_cap_usd: LegacyDecimal | None = None
    tenant_cap_usd_exact: ExactDecimal | None = None
    recorded_monthly_cost_usd: LegacyDecimal = Decimal(0)
    recorded_monthly_cost_usd_exact: ExactDecimal = Decimal(0)
    user_cap_remaining_usd: LegacyDecimal | None = None
    user_cap_remaining_usd_exact: ExactDecimal | None = None
    user_cap_percent_used: float | None = None


class UsageByAgent(DecimalCompatibilityResponse):
    agent_id: str | None
    agent_name: str | None
    cost_usd: LegacyDecimal = Decimal(0)
    cost_usd_exact: ExactDecimal = Decimal(0)
    requests: int = 0


class UsageComparison(BaseModel):
    """Changes versus preceding UTC calendar windows. Current day is in progress.

    Percent changes are in percent units; cache rate changes are percentage
    points. A zero baseline with nonzero current usage has no finite change.
    The month comparison uses the same day count, capped at the prior month's end.
    Recorded history has no preceding range, so its range changes are null.
    """

    previous_since: str | None
    previous_until: str | None
    previous_month_since: str
    previous_month_until: str
    cost_percent_change: float | None
    requests_percent_change: float | None
    input_tokens_percent_change: float | None
    output_tokens_percent_change: float | None
    cache_hit_rate_change_pp: float | None
    monthly_cost_percent_change: float | None


class UsageSummaryResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    totals: UsageTotals
    budget: UsageBudget
    comparison: UsageComparison | None = None
    by_day: list[UsageByDay]
    by_day_model: list[UsageByDayModel]
    by_model: list[UsageByModel]
    by_user: list[UsageByUser]
    by_agent: list[UsageByAgent]


class UsageAdmissionBalance(DecimalCompatibilityResponse):
    settled_usd: LegacyDecimal
    settled_usd_exact: ExactDecimal
    reserved_usd: LegacyDecimal
    reserved_usd_exact: ExactDecimal
    authorized_usd: LegacyDecimal
    authorized_usd_exact: ExactDecimal
    cap_usd: LegacyDecimal | None
    cap_usd_exact: ExactDecimal | None
    remaining_usd: LegacyDecimal | None
    remaining_usd_exact: ExactDecimal | None


class UsageFunderDiagnostic(UsageAdmissionBalance):
    subject: BudgetSubjectResponse
    generation: str
    policy_digest: str
    active_attempts: int


class UsageIndividualDiagnostic(UsageAdmissionBalance):
    principal_id: str
    principal_kind: Literal["human", "service"]
    principal: PrincipalDisplay | None = None
    limit_enabled: bool
    can_update: bool


class UsageEnforcementDiagnosticsResponse(BaseModel):
    scope_key: str
    tenant_name: str
    period_start: str
    observed_at: str
    # Budgets are always enforced; the field remains part of the diagnostics wire contract.
    chat_enforcement_enabled: Literal[True]
    policy_id: str
    policy_version: int
    primary_budget: UsageFunderDiagnostic
    user_scope: Literal["tenant_month"] = "tenant_month"
    user_budget_enabled: bool
    projection_revision: str
    principals: list[UsageIndividualDiagnostic]
    next_cursor: str | None


class UsageEnforcementQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_ids: list[str] = Field(max_length=500)

    @field_validator("user_ids")
    @classmethod
    def exact_user_ids(cls, values: list[str]) -> list[str]:
        from framework.budget.diagnostics import diagnostic_user_kind

        if any(not has_individual_budget(diagnostic_user_kind(value), value) for value in values):
            raise ValueError("Admission diagnostics require human or chat bot identities")
        return values


class UsageUserBreakdownResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    user_id: str
    totals: UsageTotals
    by_model: list[UsageByModel]


class UsageMetricsTotals(DecimalCompatibilityResponse):
    requests: int = 0
    failed_requests: int = 0
    success_rate: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    total_tokens: int = 0
    embedding_requests: int = 0
    embedding_cost_usd: LegacyDecimal = Decimal(0)
    embedding_cost_usd_exact: ExactDecimal = Decimal(0)
    active_users: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    tool_success_rate: float | None = None
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    sub_agent_success_rate: float | None = None
    feedback_total: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    feedback_positive_rate: float | None = None
    feedback_coverage: float | None = None
    assistant_messages: int = 0
    avg_request_duration_ms: float | None = None
    p50_request_duration_ms: float | None = None
    p95_request_duration_ms: float | None = None
    avg_tool_duration_ms: float | None = None
    p50_tool_duration_ms: float | None = None
    p95_tool_duration_ms: float | None = None
    avg_main_agent_run_duration_ms: float | None = None
    p95_main_agent_run_duration_ms: float | None = None
    avg_main_agent_reasoning_duration_ms: float | None = None
    p95_main_agent_reasoning_duration_ms: float | None = None
    avg_main_agent_response_duration_ms: float | None = None
    p95_main_agent_response_duration_ms: float | None = None
    avg_main_agent_direct_tool_duration_ms: float | None = None
    p95_main_agent_direct_tool_duration_ms: float | None = None
    avg_main_agent_sub_agent_duration_ms: float | None = None
    p95_main_agent_sub_agent_duration_ms: float | None = None
    avg_sub_agent_duration_ms: float | None = None
    p50_sub_agent_duration_ms: float | None = None
    p95_sub_agent_duration_ms: float | None = None
    avg_sub_agent_reasoning_duration_ms: float | None = None
    p95_sub_agent_reasoning_duration_ms: float | None = None
    avg_sub_agent_response_duration_ms: float | None = None
    p95_sub_agent_response_duration_ms: float | None = None
    avg_sub_agent_nested_tool_duration_ms: float | None = None
    p95_sub_agent_nested_tool_duration_ms: float | None = None
    avg_tool_calls_per_sub_agent_call: float | None = None
    avg_tokens_per_request: float | None = None
    requests_per_active_user: float | None = None


class UsageMetricsByDay(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD in UTC")
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    active_users: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None
    avg_sub_agent_duration_ms: float | None = None
    avg_tool_calls_per_sub_agent_call: float | None = None


class UsageMetricsEntity(BaseModel):
    daily_counts: dict[date, PositiveInt] | None = Field(
        default=None,
        description=(
            "Counts by UTC calendar day for the five highest-volume entities in this breakdown. "
            "Omitted days in a supplied map have zero activity. A null map means the entity has no chart series."
        ),
    )


class UsageMetricsByModel(UsageMetricsEntity):
    provider: str
    model: str
    requests: int = 0
    failed_requests: int = 0
    success_rate: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_hit_rate: float | None = None
    total_tokens: int = 0
    avg_duration_ms: float | None = None
    p5_duration_ms: float | None = None
    p50_duration_ms: float | None = None
    p95_duration_ms: float | None = None


class UsageMetricsByTool(UsageMetricsEntity):
    tool_name: str
    calls: int = 0
    failed_calls: int = 0
    success_rate: float | None = None
    avg_duration_ms: float | None = None
    p95_duration_ms: float | None = None
    last_called_at: str | None = None


class UsageMetricsBySubAgent(UsageMetricsEntity):
    sub_agent_name: str
    calls: int = 0
    failed_calls: int = 0
    success_rate: float | None = None
    avg_duration_ms: float | None = None
    p95_duration_ms: float | None = None
    avg_reasoning_duration_ms: float | None = None
    p95_reasoning_duration_ms: float | None = None
    avg_response_duration_ms: float | None = None
    p95_response_duration_ms: float | None = None
    avg_nested_tool_duration_ms: float | None = None
    p95_nested_tool_duration_ms: float | None = None
    avg_tool_calls_per_call: float | None = None
    last_called_at: str | None = None


class UsageMetricsByUser(BaseModel):
    user_id: str | None
    principal_type: str
    principal: PrincipalDisplay | None = None
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None


class UsageMetricsByAgent(BaseModel):
    agent_id: str | None
    agent_name: str | None
    requests: int = 0
    failed_requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    conversations: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0
    sub_agent_calls: int = 0
    failed_sub_agent_calls: int = 0
    feedback_thumbs_up: int = 0
    feedback_thumbs_down: int = 0
    avg_request_duration_ms: float | None = None


class UsageHeatmapBucket(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6, description="0=Sunday, 6=Saturday")
    day_label: str
    hour_utc: int = Field(..., ge=0, le=23)
    requests: int = 0
    active_users: int = 0
    tool_calls: int = 0
    sub_agent_calls: int = 0


class UsageMetricsComparison(BaseModel):
    """Changes against the preceding equally sized UTC calendar window.

    Today is still in progress. A zero baseline with nonzero current usage,
    or a period without measured latency, has no defined percentage change.
    """

    previous_since: str
    previous_until: str
    requests_percent_change: float | None
    active_users_percent_change: float | None
    conversations_percent_change: float | None
    p95_request_duration_ms_percent_change: float | None


class UsageMetricDeltas(UsageMetricsComparison):
    """Sub-agent deltas compare complete invocations grouped by their request start, including all child activity."""

    avg_request_duration_ms_percent_change: float | None
    p50_request_duration_ms_percent_change: float | None
    p95_tool_duration_ms_percent_change: float | None
    avg_sub_agent_duration_ms_percent_change: float | None
    avg_sub_agent_reasoning_duration_ms_percent_change: float | None
    avg_sub_agent_response_duration_ms_percent_change: float | None
    avg_sub_agent_nested_tool_duration_ms_percent_change: float | None
    avg_tool_calls_per_sub_agent_call_percent_change: float | None
    tool_calls_percent_change: float | None
    sub_agent_calls_percent_change: float | None
    requests_per_active_user_percent_change: float | None
    input_tokens_percent_change: float | None
    output_tokens_percent_change: float | None
    total_tokens_percent_change: float | None
    success_rate_percentage_point_change: float | None


class UsageMetricsComparisonResponse(BaseModel):
    range: RangeLiteral
    since: AwareDatetime
    comparison: UsageMetricDeltas | None


class UsageMetricsResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    totals: UsageMetricsTotals
    comparison: UsageMetricsComparison | None = None
    by_day: list[UsageMetricsByDay]
    by_model: list[UsageMetricsByModel]
    by_tool: list[UsageMetricsByTool]
    by_sub_agent: list[UsageMetricsBySubAgent]
    by_user: list[UsageMetricsByUser]
    by_agent: list[UsageMetricsByAgent]
    heatmap: list[UsageHeatmapBucket]


class UsageLatencyStageMetric(BaseModel):
    stage: str
    samples: int = 0
    avg_duration_ms: float | None = None
    p50_duration_ms: float | None = None
    p95_duration_ms: float | None = None


class UsageLatencyStagesResponse(BaseModel):
    range: RangeLiteral
    since: str = Field(..., description="ISO-8601 UTC start of the window, or epoch for 'all'")
    stages: list[UsageLatencyStageMetric]


class UsageEvent(DecimalCompatibilityResponse):
    id: str
    created_at: str
    usage_event_key: str | None = None
    tenant_name: str
    user_id: str | None = None
    principal_type: str
    agent_id: str | None = None
    agent_name: str | None = None
    conversation_id: str | None = None
    call_id: str | None = None
    provider: str
    model_name: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    input_cost_usd: LegacyDecimal | None = None
    input_cost_usd_exact: ExactDecimal | None = None
    output_cost_usd: LegacyDecimal | None = None
    output_cost_usd_exact: ExactDecimal | None = None
    cached_cost_usd: LegacyDecimal | None = None
    cached_cost_usd_exact: ExactDecimal | None = None
    cache_write_cost_usd: LegacyDecimal | None = None
    cache_write_cost_usd_exact: ExactDecimal | None = None
    total_cost_usd: LegacyDecimal | None = Field(
        default=None,
        description="Immutable event cost before append-only adjustments.",
    )
    total_cost_usd_exact: ExactDecimal | None = None
    adjustments_usd: LegacyDecimal | None = Field(
        default=None,
        description="Sum of adjustments applied to the immutable component costs.",
    )
    adjustments_usd_exact: ExactDecimal | None = None
    pricing_version: str | None = None
    pricing_basis: dict[str, object] = Field(default_factory=dict)
    duration_ms: int | None = None
    success: bool
    error_type: str | None = None
    metadata: dict[str, object] = Field(default_factory=dict)


class UsageEventsResponse(BaseModel):
    range: RangeLiteral
    since: str
    limit: int
    offset: Literal[0] = 0
    total: None = None
    has_more: bool
    next_cursor: str | None = None
    events: list[UsageEvent]


_DAY_LABELS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def _failed_execution_call_case(alias: str = "") -> str:
    """SQL CASE for real tool/sub-agent execution failures.

    Counts only ``status = 'failed'``. Cancellations remain excluded from Failed.
    """
    prefix = f"{alias}." if alias else ""
    return f"CASE WHEN COALESCE({prefix}status, '') = 'failed' THEN 1 ELSE 0 END"


def _non_success_completed_outcomes_sql() -> str:
    outcomes = (
        TERMINAL_OUTCOME_APPROVAL_DENIED,
        TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
        TERMINAL_OUTCOME_QUESTION_TIMEOUT,
    )
    return ", ".join(f"'{outcome}'" for outcome in outcomes)


def _successful_execution_flag_expr(
    *,
    request_alias: str,
    response_alias: str,
) -> str:
    """Classify executions using the sparse false-result index, without detoasting successful results."""
    req = f"{request_alias}."
    resp = f"{response_alias}."
    outcomes = _non_success_completed_outcomes_sql()
    return f"""CASE
            WHEN COALESCE({req}status, '') = 'completed'
             AND COALESCE(
                    {resp}extra_metadata->>'terminal_outcome',
                    {req}extra_metadata->>'terminal_outcome',
                    ''
                 ) NOT IN ({outcomes})
             AND NOT EXISTS (
                 SELECT 1 FROM conversation_parts unexecuted_response
                 WHERE unexecuted_response.id = {resp}id
                   AND unexecuted_response.output_data->>'executed' = 'false'
             )
            THEN 1 ELSE 0 END"""  # noqa: S608  # QRY-5: req/resp aliases are literals from callers; outcomes is the fixed _non_success_completed_outcomes_sql() list


def _part_duration_ms_expr(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"COALESCE({prefix}duration_ms::double precision, "
        f"CASE WHEN {prefix}completed_at IS NOT NULL AND {prefix}started_at IS NOT NULL "
        f"THEN GREATEST(EXTRACT(EPOCH FROM ({prefix}completed_at - {prefix}started_at)) * 1000.0, 0.0) "
        "ELSE NULL END)"
    )


def _timestamp_duration_ms_expr(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {prefix}completed_at IS NOT NULL AND {prefix}started_at IS NOT NULL "
        f"THEN GREATEST(EXTRACT(EPOCH FROM ({prefix}completed_at - {prefix}started_at)) * 1000.0, 0.0) "
        "ELSE NULL END"
    )


def _tool_call_rows_cte(*, bounded: bool = False) -> str:
    until = "AND req.started_at < :history_until" if bounded else ""
    return f"""
        tool_call_rows AS (
            SELECT
                COALESCE(NULLIF(req.tool_name, ''), 'Unknown') AS tool_name,
                req.status,
                {_part_duration_ms_expr("req")} AS duration_ms,
                req.started_at,
                CASE WHEN COALESCE(req.status, '') = 'failed' THEN 1 ELSE 0 END AS is_failed,
                {_successful_execution_flag_expr(request_alias="req", response_alias="resp")} AS is_successful
            FROM conversation_parts req
            LEFT JOIN conversation_parts resp
              ON resp.id = req.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'
             AND resp.conversation_id = req.conversation_id
            WHERE req.part_type = 'tool_request'
              AND req.started_at >= :history_since
              {until}
        )"""  # noqa: S608  # QRY-5: until is one of two fixed clauses chosen by `bounded`; other parts are in-module expression helpers


def _sub_agent_calls_cte(*, bounded: bool = False) -> str:
    until = "AND cp.started_at < :history_until" if bounded else ""
    return f"""
        sub_agent_calls AS (
            SELECT
                cp.id,
                cp.conversation_id,
                cp.call_id,
                cp.tool_name,
                cp.status,
                {_part_duration_ms_expr("cp")} AS duration_ms,
                cp.started_at,
                CASE WHEN COALESCE(cp.status, '') = 'failed' THEN 1 ELSE 0 END AS is_failed,
                {_successful_execution_flag_expr(request_alias="cp", response_alias="resp")} AS is_successful
            FROM conversation_parts cp
            LEFT JOIN conversation_parts resp
              ON resp.id = cp.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'
             AND resp.conversation_id = cp.conversation_id
            WHERE cp.part_type = 'sub_agent_request'
              AND cp.started_at >= :history_since
              {until}
        )"""  # noqa: S608  # QRY-5: until is one of two fixed clauses chosen by `bounded`; other parts are in-module expression helpers


def _sub_agent_tool_counts_cte() -> str:
    return """
        sub_agent_tool_counts AS (
            SELECT
                sa.id AS sub_agent_part_id,
                COUNT(tool_part.id) AS tool_calls
            FROM sub_agent_calls sa
            LEFT JOIN conversation_parts tool_part
                ON tool_part.part_type = 'tool_request'
               AND tool_part.conversation_id = sa.conversation_id
               AND tool_part.parent_call_id = sa.call_id
            GROUP BY sa.id
        )"""


def _sub_agent_step_breakdown_ctes() -> str:
    return f"""
        sub_agent_child_durations AS (
            SELECT
                sa.id AS sub_agent_part_id,
                child.part_type,
                {_part_duration_ms_expr("child")} AS duration_ms
            FROM sub_agent_calls sa
            JOIN conversation_parts child
                ON child.conversation_id = sa.conversation_id
               AND child.parent_call_id = sa.call_id
               AND child.part_type IN ('agent_reasoning', 'agent_text', 'tool_request')
        ),
        sub_agent_step_breakdown AS (
            SELECT
                sa.id AS sub_agent_part_id,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'agent_reasoning'
                      AND sacd.duration_ms IS NOT NULL
                ) AS reasoning_duration_ms,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'agent_text'
                      AND sacd.duration_ms IS NOT NULL
                ) AS response_duration_ms,
                SUM(sacd.duration_ms) FILTER (
                    WHERE sacd.part_type = 'tool_request'
                      AND sacd.duration_ms IS NOT NULL
                ) AS nested_tool_duration_ms
            FROM sub_agent_calls sa
            LEFT JOIN sub_agent_child_durations sacd ON sacd.sub_agent_part_id = sa.id
            GROUP BY sa.id
        )"""  # noqa: S608  # QRY-5: only _part_duration_ms_expr("child"), a fixed expression helper, is interpolated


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


def _required_int_row_value(row: Any, key: str) -> int:
    # Callers pass aggregate aliases that must be selected with
    # COALESCE(..., 0); missing/null values indicate a query contract bug.
    try:
        value = row[key]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"Usage query row is missing required aggregate column {key!r}") from exc
    if value is None:
        raise RuntimeError(f"Usage query row has null required aggregate column {key!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Usage query row has non-numeric aggregate column {key!r}: {value!r}") from exc


def _cache_usage_row_fields(row: Any) -> CacheUsageFields:
    return _cache_usage_fields(
        _required_int_row_value(row, "input_tokens"),
        _required_int_row_value(row, "cached_tokens"),
        _required_int_row_value(row, "cache_write_tokens"),
    )


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _money(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


def _iso_z(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        stamped = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamped.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _heatmap_seed() -> dict[tuple[int, int], UsageHeatmapBucket]:
    return {
        (day, hour): UsageHeatmapBucket(day_of_week=day, day_label=_DAY_LABELS[day], hour_utc=hour)
        for day in range(7)
        for hour in range(24)
    }


def _event_filters(
    *,
    user_id: str | None,
    agent_id: str | None,
    provider: str | None,
    model: str | None,
    success: bool | None,
) -> tuple[str, dict[str, object]]:
    clauses = ["created_at >= :since"]
    params: dict[str, object] = {}
    if user_id is not None:
        clauses.append("user_id = :user_id")
        params["user_id"] = user_id
    if agent_id is not None:
        clauses.append("agent_id = :agent_id")
        params["agent_id"] = agent_id
    if provider is not None:
        clauses.append("provider = :provider")
        params["provider"] = provider
    if model is not None:
        clauses.append("model_name = :model")
        params["model"] = model
    if success is not None:
        clauses.append("success = :success")
        params["success"] = success
    return " AND ".join(clauses), params


def _usage_events_filter_fingerprint(
    *,
    range_: RangeLiteral,
    user_id: str | None,
    agent_id: str | None,
    provider: str | None,
    model: str | None,
    success: bool | None,
) -> str:
    document = {
        "range": range_,
        "user_id": user_id,
        "agent_id": agent_id,
        "provider": provider,
        "model": model,
        "success": success,
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _encode_usage_events_cursor(
    *,
    since: datetime,
    created_at: datetime,
    event_id: uuid.UUID,
    filter_fingerprint: str,
) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "since": since.isoformat(),
            "created_at": created_at.isoformat(),
            "id": str(event_id),
            "filter": filter_fingerprint,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_usage_events_cursor(
    cursor: str,
    *,
    filter_fingerprint: str,
) -> tuple[datetime, datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise ValueError
        if payload.get("filter") != filter_fingerprint:
            raise ValueError
        since = datetime.fromisoformat(str(payload["since"]))
        created_at = datetime.fromisoformat(str(payload["created_at"]))
        event_id = uuid.UUID(str(payload["id"]))
        if since.tzinfo is None or created_at.tzinfo is None:
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid or mismatched usage-events cursor.") from exc
    return since.astimezone(timezone.utc), created_at.astimezone(timezone.utc), event_id


def _usage_event_from_row(row: Mapping[str, Any]) -> UsageEvent:
    data = dict(row)
    data["id"] = str(data["id"])
    data["created_at"] = _iso_z(data["created_at"]) or ""
    data["pricing_basis"] = data.get("pricing_basis") or {}
    data["metadata"] = data.get("metadata") or {}
    return UsageEvent(**data)


async def _query_usage_events(
    *,
    current_user: AuthenticatedPrincipal,
    range_: RangeLiteral,
    limit: int,
    cursor: str | None,
    user_id: str | None,
    agent_id: str | None,
    provider: str | None,
    model: str | None,
    success: bool | None,
) -> UsageEventsResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage events.")
    filter_fingerprint = _usage_events_filter_fingerprint(
        range_=range_,
        user_id=user_id,
        agent_id=agent_id,
        provider=provider,
        model=model,
        success=success,
    )
    cursor_created_at: datetime | None = None
    cursor_id: uuid.UUID | None = None
    if cursor is None:
        since = _resolve_since(range_, datetime.now(timezone.utc))
    else:
        since, cursor_created_at, cursor_id = _decode_usage_events_cursor(
            cursor,
            filter_fingerprint=filter_fingerprint,
        )
    where_sql, filter_params = _event_filters(
        user_id=user_id,
        agent_id=agent_id,
        provider=provider,
        model=model,
        success=success,
    )
    params: dict[str, object] = {
        "since": since,
        "fetch_limit": limit + 1,
        **filter_params,
    }
    if cursor_created_at is not None and cursor_id is not None:
        where_sql += " AND (created_at, id) < (:cursor_created_at, :cursor_id)"
        params["cursor_created_at"] = cursor_created_at
        params["cursor_id"] = cursor_id
    events_sql = sa.text(
        f"""
        WITH page_events AS MATERIALIZED (
            SELECT
                event.id,
                event.created_at,
                event.usage_event_key,
                event.tenant_name,
                event.user_id,
                event.principal_type,
                event.agent_id,
                event.agent_name,
                event.conversation_id,
                event.call_id,
                event.provider,
                event.model_name,
                event.input_tokens,
                event.output_tokens,
                event.cached_tokens,
                event.cache_write_tokens,
                event.reasoning_tokens,
                event.input_cost_usd,
                event.output_cost_usd,
                event.cached_cost_usd,
                event.cache_write_cost_usd,
                event.total_cost_usd,
                event.pricing_version,
                event.pricing_basis,
                event.duration_ms,
                event.success,
                event.error_type,
                event.metadata,
                event.accounting_contract_version
            FROM llm_usage_events event
            WHERE {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT :fetch_limit
        ),
        adjustment_totals AS (
            SELECT
                adjustment.usage_event_id,
                SUM(adjustment.amount_usd) AS total_cost_usd
            FROM llm_usage_adjustments adjustment
            JOIN page_events event ON event.id = adjustment.usage_event_id
            GROUP BY adjustment.usage_event_id
        )
        SELECT
            event.id,
            event.created_at,
            event.usage_event_key,
            event.tenant_name,
            event.user_id,
            event.principal_type,
            event.agent_id,
            event.agent_name,
            event.conversation_id,
            event.call_id,
            event.provider,
            event.model_name,
            event.input_tokens,
            event.output_tokens,
            event.cached_tokens,
            event.cache_write_tokens,
            event.reasoning_tokens,
            CASE WHEN event.accounting_contract_version = 1 THEN event.input_cost_usd END AS input_cost_usd,
            CASE WHEN event.accounting_contract_version = 1 THEN event.output_cost_usd END AS output_cost_usd,
            CASE WHEN event.accounting_contract_version = 1 THEN event.cached_cost_usd END AS cached_cost_usd,
            CASE
                WHEN event.accounting_contract_version = 1 THEN event.cache_write_cost_usd
            END AS cache_write_cost_usd,
            CASE
                WHEN event.accounting_contract_version = 1
                    THEN event.total_cost_usd
            END AS total_cost_usd,
            CASE
                WHEN event.accounting_contract_version = 1 THEN COALESCE(adjustments.total_cost_usd, 0)
            END AS adjustments_usd,
            CASE WHEN event.accounting_contract_version = 1 THEN event.pricing_version END AS pricing_version,
            CASE
                WHEN event.accounting_contract_version = 1 THEN event.pricing_basis
                ELSE '{{}}'::jsonb
            END AS pricing_basis,
            event.duration_ms,
            event.success,
            event.error_type,
            CASE
                WHEN event.accounting_contract_version = 1 THEN event.metadata
                ELSE event.metadata - 'provider_usage'
            END AS metadata
        FROM page_events event
        LEFT JOIN adjustment_totals adjustments ON adjustments.usage_event_id = event.id
        ORDER BY event.created_at DESC, event.id DESC
        """  # noqa: S608  # QRY-5: where_sql is the fixed clause list from _event_filters plus the literal cursor clause; values are bound
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (await session.execute(events_sql, params)).mappings().all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    next_cursor = None
    if has_more and page_rows:
        last = page_rows[-1]
        next_cursor = _encode_usage_events_cursor(
            since=since,
            created_at=last["created_at"],
            event_id=uuid.UUID(str(last["id"])),
            filter_fingerprint=filter_fingerprint,
        )
    return UsageEventsResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
        events=[_usage_event_from_row(row) for row in page_rows],
    )


@router.get("/events", response_model=UsageEventsResponse)
async def get_usage_events(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0, le=0, description="Deprecated; use cursor-based pagination."),
    cursor: str | None = Query(None, min_length=1, max_length=2048),
    user_id: str | None = None,
    agent_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    success: bool | None = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> UsageEventsResponse:
    """Return keyset-paginated durable LLM usage events for admin drilldown."""
    return await _query_usage_events(
        current_user=current_user,
        range_=range_,
        limit=limit,
        cursor=cursor,
        user_id=user_id,
        agent_id=agent_id,
        provider=provider,
        model=model,
        success=success,
    )


@router.get("/user-breakdown", response_model=UsageUserBreakdownResponse)
async def get_usage_user_breakdown(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    user_id: str = Query(..., min_length=1, description="Exact user id to drill into."),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> UsageUserBreakdownResponse:
    """Aggregate cost and request totals for one tenant user by provider/model."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage summaries.")
    tenant = current_user.tenant_name
    now = datetime.now(timezone.utc)
    since = _resolve_since(range_, now)
    params = {"tenant": tenant, "since": since, "user_id": user_id}

    totals_sql = _usage_query(
        """
        SELECT
            COALESCE(MAX(user_id), :user_id) AS user_id,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COUNT(*) FILTER (WHERE is_embedding) AS embedding_requests,
            COALESCE(SUM(total_cost_usd) FILTER (WHERE is_embedding), 0) AS embedding_cost_usd
        FROM usage_rows
        WHERE user_id = :user_id
        """
    )
    by_model_sql = _usage_query(
        """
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
            COUNT(*) AS requests
        FROM usage_rows
        WHERE user_id = :user_id
        GROUP BY provider, model_name, is_embedding
        ORDER BY cost_usd DESC, requests DESC, model_name ASC
        """
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        # Aggregate without GROUP BY returns one row even when the user has no usage rows.
        totals_row = (await session.execute(totals_sql, params)).mappings().one()
        by_model_rows = (await session.execute(by_model_sql, params)).mappings().all()

    totals = UsageTotals(
        cost_usd=_money(totals_row["cost_usd"]),
        input_tokens=int(totals_row["input_tokens"]),
        output_tokens=int(totals_row["output_tokens"]),
        **_cache_usage_row_fields(totals_row),
        reasoning_tokens=int(totals_row["reasoning_tokens"]),
        total_tokens=int(totals_row["input_tokens"]) + int(totals_row["output_tokens"]),
        requests=int(totals_row["requests"]),
        failed_requests=int(totals_row["failed_requests"]),
        embedding_requests=int(totals_row["embedding_requests"]),
        embedding_cost_usd=_money(totals_row["embedding_cost_usd"]),
    )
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

    logger.info(
        f"Usage user breakdown served for tenant={tenant} range={range_}",
        event="usage.user_breakdown.served",
        data={
            "tenant": tenant,
            "range": range_,
            "user_id": user_id,
            "requests": totals.requests,
            "cost_usd": totals.cost_usd,
            "models": len(by_model),
        },
    )

    return UsageUserBreakdownResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        user_id=user_id,
        totals=totals,
        by_model=by_model,
    )


_CSV_FORMULA_CHARS = ("=", "+", "-", "@")
_CSV_FORMULA_PREFIXES = (*_CSV_FORMULA_CHARS, "\t", "\r")


def _csv_safe_cell(value: object) -> object:
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip()
    if value.startswith(_CSV_FORMULA_PREFIXES) or (stripped and stripped[0] in _CSV_FORMULA_CHARS):
        return f"'{value}"
    return value


@router.get("/events.csv", response_class=Response, responses=download_responses("text/csv"))
async def export_usage_events_csv(
    range_: RangeLiteral = Query("7d", alias="range", description="Time window: 7d|30d|90d|all"),
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0, le=0, description="Deprecated; use cursor-based pagination."),
    cursor: str | None = Query(None, min_length=1, max_length=2048),
    user_id: str | None = None,
    agent_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    success: bool | None = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    """Export durable LLM usage events as CSV for finance/audit workflows."""
    payload = await _query_usage_events(
        current_user=current_user,
        range_=range_,
        limit=limit,
        cursor=cursor,
        user_id=user_id,
        agent_id=agent_id,
        provider=provider,
        model=model,
        success=success,
    )
    output = io.StringIO()
    fieldnames = [
        "created_at",
        "usage_event_key",
        "user_id",
        "principal_type",
        "agent_id",
        "agent_name",
        "conversation_id",
        "call_id",
        "provider",
        "model_name",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
        "adjustments_usd",
        "pricing_version",
        "pricing_basis",
        "duration_ms",
        "success",
        "error_type",
        "metadata",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for event in payload.events:
        row = event.model_dump()
        row["pricing_basis"] = json.dumps(row["pricing_basis"], sort_keys=True)
        row["metadata"] = json.dumps(row["metadata"], sort_keys=True)
        writer.writerow({field: _csv_safe_cell(row.get(field)) for field in fieldnames})
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="agentflow-usage-events.csv"'},
    )


async def _admission_diagnostics_response(
    current_user: AuthenticatedPrincipal,
    *,
    limit: int = 500,
    cursor: str | None = None,
    user_ids: list[str] | None = None,
) -> UsageEnforcementDiagnosticsResponse:
    from framework.budget.diagnostics import human_remaining, read_admission_diagnostics
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_runtime import AuthorityNotEnrolled
    from framework.budget.policy_store import BudgetPolicyNotProvisionedError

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
    except AuthorityNotEnrolled as exc:
        raise HTTPException(
            status_code=503, detail=str(exc), headers={"X-Budget-Authority-Status": "not_enrolled"}
        ) from exc
    except (AuthorityUnavailable, BudgetPolicyNotProvisionedError) as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "30"}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    state, fence = page.funder, page.funder.fence
    can_update_user = "user" in _enabled_guardrails(current_user)
    async with _usage_metric_query_gate(db), db.async_session_factory() as session:
        bot_displays = await load_channel_principal_displays(
            session,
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
            subject=context.funder_subject.model_dump(),
            generation=str(fence.generation),
            policy_digest=fence.policy_digest,
            active_attempts=state.active_attempts,
            settled_usd=state.settled_usd,
            reserved_usd=state.reserved_usd,
            authorized_usd=state.settled_usd + state.reserved_usd,
            cap_usd=fence.cap_usd,
            remaining_usd=state.available_usd,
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
                settled_usd=row.settled,
                reserved_usd=row.reserved,
                authorized_usd=row.settled + row.reserved,
                cap_usd=row.cap,
                remaining_usd=human_remaining(row),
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
    current_user: AuthenticatedPrincipal = Depends(resolve_scoped_budget_principal),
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

    from framework.billing.scoped_usage_summary import reporting_scope_predicate
    from framework.budget.providers import tenant_budget_context

    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    scope_sql, scope_params = reporting_scope_predicate(entitlement, context)

    db = await get_database()
    month_since = _month_start(now)
    previous_since = since - timedelta(days=_RANGE_DAYS[range_]) if range_ != "all" else since
    previous_month_since = _month_start(month_since - timedelta(days=1))
    previous_month_until = min(previous_month_since + timedelta(days=now.day), month_since)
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
    async with db.async_session_factory() as session:
        with start_span("usage.summary.ledger"):
            row = (
                (
                    await session.execute(
                        _usage_summary_query(queries, scope_sql=scope_sql),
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
                    )
                )
                .mappings()
                .one()
            )
    # Cast JSON to text in SQL so the driver cannot round NUMERIC through
    # binary floats before exact money reaches the response serializer.
    if not row["ready"]:
        raise HTTPException(
            status_code=503,
            detail="Historical cost summaries are refreshing. Please retry.",
            headers={"Retry-After": "30"},
        )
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
    monthly_user_spend_by_id = {
        user_id: row for row in monthly_user_spend_rows if (user_id := _usage_user_id(row["user_id"]))
    }
    user_ids_set: set[str] = set(monthly_user_spend_by_id)
    for row in by_user_rows:
        user_id = _usage_user_id(row["user_id"])
        if user_id:
            user_ids_set.add(user_id)
    async with _usage_metric_query_gate(db), db.async_session_factory() as session:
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
            raise HTTPException(503, "Budget policy is not provisioned.") from exc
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
        recorded_monthly_cost_usd=durable_spend,
        remaining_usd=max(cap - durable_spend, Decimal(0)),
        percent_used=float(durable_spend / cap * Decimal(100)) if cap > 0 else 0.0,
    )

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


def _usage_comparison_queries() -> dict[str, sa.TextClause]:
    usage_rows = usage_rows_cte(bounded=True)
    usage_totals_sql = sa.text(
        f"""{usage_rows}
        SELECT
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
            COUNT(*) FILTER (WHERE is_embedding) AS embedding_requests,
            COALESCE(SUM(total_cost_usd) FILTER (WHERE is_embedding), 0) AS embedding_cost_usd,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_request_duration_ms,
            percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p50_request_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p95_request_duration_ms
        FROM usage_rows
        """  # noqa: S608  # QRY-5: usage_rows is the fixed usage_rows_cte(bounded=True) CTE text
    )
    return {"usage_totals": usage_totals_sql, **_usage_operational_total_queries(bounded=True)}


def _usage_operational_total_queries(*, bounded: bool = False) -> dict[str, sa.TextClause]:
    usage_rows = usage_rows_cte(bounded=bounded)
    conversation_until = "AND created_at < :history_until" if bounded else ""
    run_until = "AND cr.started_at < :history_until" if bounded else ""
    part_until = "AND cp.started_at < :history_until" if bounded else ""
    conversation_run_duration_ms = _timestamp_duration_ms_expr("cr")
    conversation_part_duration_ms = _part_duration_ms_expr("cp")
    conversation_activity_sql = sa.text(
        f"""{usage_rows}
        SELECT COUNT(DISTINCT user_id) AS active_users,
               COUNT(*) FILTER (WHERE is_conversation) AS conversations
        FROM (
            SELECT user_id, FALSE AS is_conversation
            FROM usage_rows
            WHERE user_id IS NOT NULL
              AND principal_type = 'human'
            GROUP BY user_id

            UNION ALL

            SELECT owner_user_id AS user_id, TRUE AS is_conversation
            FROM conversations
            WHERE created_at >= :history_since {conversation_until}
        ) activity_rows
        """  # noqa: S608  # QRY-5: usage_rows is fixed CTE text; conversation_until is one of two literal clauses chosen by `bounded`
    )
    tool_totals_sql = sa.text(
        f"""
        WITH {_tool_call_rows_cte(bounded=bounded)}
        SELECT
            COUNT(*) AS tool_calls,
            COALESCE(SUM(is_failed), 0) AS failed_tool_calls,
            COALESCE(SUM(is_successful), 0) AS successful_tool_calls,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_tool_duration_ms,
            percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p50_tool_duration_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                FILTER (WHERE duration_ms IS NOT NULL) AS p95_tool_duration_ms
        FROM tool_call_rows
        """  # noqa: S608  # QRY-5: only the _tool_call_rows_cte() helper's fixed CTE text is interpolated
    )
    latency_totals_sql = sa.text(
        f"""
        WITH main_agent_run_durations AS (
            SELECT {conversation_run_duration_ms} AS duration_ms
            FROM conversation_runs cr
            WHERE cr.started_at >= :history_since {run_until}
              AND cr.completed_at IS NOT NULL
        ),
        -- Separate row sets let each branch use its covering partial index.
        main_agent_parts AS (
            SELECT cp.part_type, {conversation_part_duration_ms} AS duration_ms
            FROM conversation_parts cp
            WHERE cp.started_at >= :history_since {part_until}
              AND cp.completed_at IS NOT NULL
              AND cp.part_type IN ('agent_reasoning', 'agent_text')
              AND cp.parent_call_id IS NULL

            UNION ALL

            SELECT cp.part_type, {conversation_part_duration_ms} AS duration_ms
            FROM (
                SELECT 'tool_request' AS part_type, started_at, completed_at, duration_ms,
                       conversation_id, parent_call_id
                FROM conversation_parts req
                WHERE req.part_type = 'tool_request'
                UNION ALL
                SELECT 'sub_agent_request' AS part_type, started_at, completed_at, duration_ms,
                       conversation_id, parent_call_id
                FROM conversation_parts req
                WHERE req.part_type = 'sub_agent_request'
            ) cp
            WHERE cp.started_at >= :history_since {part_until}
              AND cp.completed_at IS NOT NULL
              AND (
                  cp.parent_call_id IS NULL
                  OR NOT EXISTS (
                      SELECT 1 FROM conversation_parts sa_lookup
                      WHERE sa_lookup.part_type = 'sub_agent_request'
                        AND sa_lookup.conversation_id = cp.conversation_id
                        AND sa_lookup.call_id = cp.parent_call_id
                        AND sa_lookup.call_id IS NOT NULL
                  )
              )
        ),
{_sub_agent_calls_cte(bounded=bounded)},
{_sub_agent_tool_counts_cte()},
{_sub_agent_step_breakdown_ctes()},
        sub_agent_totals AS (
            SELECT
                COUNT(*) AS sub_agent_calls,
                COALESCE(SUM(sa.is_failed), 0) AS failed_sub_agent_calls,
                COALESCE(SUM(sa.is_successful), 0) AS successful_sub_agent_calls,
                AVG(sa.duration_ms) FILTER (WHERE sa.duration_ms IS NOT NULL) AS avg_sub_agent_duration_ms,
                percentile_cont(0.50) WITHIN GROUP (ORDER BY sa.duration_ms)
                    FILTER (WHERE sa.duration_ms IS NOT NULL) AS p50_sub_agent_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY sa.duration_ms)
                    FILTER (WHERE sa.duration_ms IS NOT NULL) AS p95_sub_agent_duration_ms,
                AVG(stc.tool_calls::float) AS avg_tool_calls_per_sub_agent_call
            FROM sub_agent_calls sa
            LEFT JOIN sub_agent_tool_counts stc ON stc.sub_agent_part_id = sa.id
        ),
        main_agent_run_totals AS (
            SELECT
                AVG(duration_ms) FILTER (
                    WHERE duration_ms IS NOT NULL
                ) AS avg_main_agent_run_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (WHERE duration_ms IS NOT NULL) AS p95_main_agent_run_duration_ms
            FROM main_agent_run_durations
        ),
        main_agent_step_totals AS (
            SELECT
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'agent_reasoning'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_reasoning_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'agent_reasoning'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_reasoning_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'agent_text'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_response_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'agent_text'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_response_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'tool_request'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_direct_tool_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'tool_request'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_direct_tool_duration_ms,
                AVG(duration_ms) FILTER (
                    WHERE part_type = 'sub_agent_request'
                      AND duration_ms IS NOT NULL
                ) AS avg_main_agent_sub_agent_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (
                        WHERE part_type = 'sub_agent_request'
                          AND duration_ms IS NOT NULL
                    ) AS p95_main_agent_sub_agent_duration_ms
            FROM main_agent_parts
        ),
        sub_agent_step_totals AS (
            SELECT
                AVG(reasoning_duration_ms) FILTER (
                    WHERE reasoning_duration_ms IS NOT NULL
                ) AS avg_sub_agent_reasoning_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY reasoning_duration_ms)
                    FILTER (WHERE reasoning_duration_ms IS NOT NULL) AS p95_sub_agent_reasoning_duration_ms,
                AVG(response_duration_ms) FILTER (
                    WHERE response_duration_ms IS NOT NULL
                ) AS avg_sub_agent_response_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY response_duration_ms)
                    FILTER (WHERE response_duration_ms IS NOT NULL) AS p95_sub_agent_response_duration_ms,
                AVG(nested_tool_duration_ms) FILTER (
                    WHERE nested_tool_duration_ms IS NOT NULL
                ) AS avg_sub_agent_nested_tool_duration_ms,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY nested_tool_duration_ms)
                    FILTER (WHERE nested_tool_duration_ms IS NOT NULL) AS p95_sub_agent_nested_tool_duration_ms
            FROM sub_agent_step_breakdown
        )
        SELECT *
        FROM sub_agent_totals
        CROSS JOIN main_agent_run_totals
        CROSS JOIN main_agent_step_totals
        CROSS JOIN sub_agent_step_totals
        """  # noqa: S608  # QRY-5: duration exprs come from fixed helpers; run_until/part_until are literal clauses chosen by `bounded`
    )
    return {
        "conversation_activity": conversation_activity_sql,
        "tool_totals": tool_totals_sql,
        "latency_totals": latency_totals_sql,
    }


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
        raise HTTPException(status_code=422, detail="The Usage window does not match the selected range.")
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
        raise HTTPException(status_code=500, detail="Failed to load usage comparisons") from exc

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


class SkillUsageRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_name: str | None
    file_path: str | None
    calls: int
    successful_reads: int
    failed_calls: int
    listings: int
    searches: int
    other_calls: int


class SkillUsageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range: RangeLiteral
    since: str
    rows: list[SkillUsageRow]
    has_more: bool


@router.get("/metrics/skills", response_model=SkillUsageResponse)
@_bounded_usage_metric_read
async def get_skill_usage(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    range_: Annotated[RangeLiteral, Query(alias="range")] = "7d",
    skill_name: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> SkillUsageResponse:
    """Bundle calls, or read-only file activity for one exact requested skill name.

    Names come from recorded requests, including unsuccessful guesses, rather
    than the current catalog. Removed skills remain visible in historical usage.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for usage metrics.")
    tenant = current_user.tenant_name
    context = current_user.runtime_budget_context or tenant_budget_context(tenant)
    entitlement = await _reporting_entitlement(current_user, context)
    since = _resolve_since(range_, datetime.now(timezone.utc))
    # Missing action is the tool's read default. An explicitly invalid action
    # stays unclassified, never a successful read. Listings/searches target
    # bundles or directories, so they do not become file-load rows.
    action = "CASE WHEN req.input_data ? 'action' THEN req.input_data->>'action' ELSE 'read' END"
    file_column = "COALESCE(req.input_data->>'file_path', 'SKILL.md')" if skill_name is not None else "NULL::text"
    skill_filter = (
        f"AND req.input_data->>'skill_name' = :skill_name AND ({action}) = 'read'" if skill_name is not None else ""
    )
    # Classify once rather than rereading large response JSONB in every aggregate.
    sql = sa.text(f"""
        WITH skill_calls AS MATERIALIZED (
            SELECT req.input_data->>'skill_name' AS skill_name,
                   {file_column} AS file_path,
                   {action} AS action,
                   req.status,
                   {_successful_execution_flag_expr(request_alias="req", response_alias="resp")} AS is_successful
            FROM conversation_parts req
            LEFT JOIN conversation_parts resp
              ON resp.id = req.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'
             AND resp.conversation_id = req.conversation_id
            WHERE req.part_type = 'tool_request'
              AND req.tool_name = 'load_skill'
              AND req.started_at >= :history_since
              {skill_filter}
        ), counts AS (
            SELECT skill_name, file_path, COUNT(*) AS calls,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'read') AS successful_reads,
                   COUNT(*) FILTER (WHERE status = 'failed') AS failed_calls,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'list') AS listings,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'search') AS searches
            FROM skill_calls
            GROUP BY skill_name, file_path
        )
        SELECT *, calls - successful_reads - failed_calls - listings - searches AS other_calls
        FROM counts
        ORDER BY calls DESC, skill_name ASC NULLS LAST, file_path ASC NULLS LAST
        LIMIT :limit OFFSET :offset
    """)  # noqa: S608  # QRY-5: action/file_column/skill_filter are literals chosen by `skill_name is None`; skill_name itself is bound
    params: dict[str, object] = {
        "tenant": tenant,
        "history_since": _history_since(since),
        "skill_name": skill_name,
        "limit": limit + 1,
        "offset": offset,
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
        raise HTTPException(status_code=500, detail="Failed to load skill usage") from exc
    rows = results["skill_usage"]
    return SkillUsageResponse(
        range=range_,
        since=since.isoformat().replace("+00:00", "Z"),
        rows=[SkillUsageRow(**row) for row in rows[:limit]],
        has_more=len(rows) > limit,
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
    params = {"tenant": tenant, "since": since, "history_since": _history_since(since), "top_limit": top_limit}
    # GROUPING distinguishes the total even when a provider has a null dimension.
    # Keep it first so LIMIT applies only to the model breakdown.
    request_metrics_sql = _usage_query(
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
            LIMIT {_USAGE_ENTITY_TREND_LIMIT}
        ),
        -- Aggregate before the null-safe leader join so it cannot rescan the
        -- full ledger once for each of the five selected models.
        model_days AS MATERIALIZED (
            SELECT src.provider, src.model_name AS model,
                   to_char(src.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day, COUNT(*) AS count
            FROM llm_usage_events src
            WHERE src.tenant_name = :tenant AND src.created_at >= :since
            GROUP BY src.provider, src.model_name, day
        ), model_history AS (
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
        """  # noqa: S608  # QRY-5: only the module constant _USAGE_ENTITY_TREND_LIMIT is interpolated
    )
    feedback_totals_sql = sa.text(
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
    usage_by_day_sql = _usage_query(
        """
        SELECT
            to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_request_duration_ms
        FROM usage_rows
        GROUP BY 1
        ORDER BY 1 ASC
        """
    )
    conversations_by_day_sql = sa.text(
        """
        SELECT
            to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day,
            COUNT(*) AS conversations
        FROM conversations
        WHERE created_at >= :history_since
        GROUP BY 1
        ORDER BY 1 ASC
        """
    )
    active_users_by_day_sql = _usage_query(
        """
        SELECT day, COUNT(DISTINCT user_id) AS active_users
        FROM (
            SELECT
                to_char(date_trunc('day', created_at AT TIME ZONE 'UTC'), 'YYYY-MM-DD') AS day,
                user_id
            FROM usage_rows
            WHERE user_id IS NOT NULL
              AND principal_type = 'human'
            GROUP BY 1, 2

            UNION ALL

            SELECT
                to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day,
                owner_user_id AS user_id
            FROM conversations
            WHERE owner_user_id IS NOT NULL
              AND created_at >= :history_since
            GROUP BY 1, 2
        ) active_user_rows
        GROUP BY day
        ORDER BY day ASC
        """
    )
    tools_by_day_sql = sa.text(
        f"""
        SELECT
            to_char(date_trunc('day', started_at), 'YYYY-MM-DD') AS day,
            COUNT(*) AS tool_calls,
            COALESCE(
                SUM({_failed_execution_call_case()}),
                0
            ) AS failed_tool_calls
        FROM conversation_parts
        WHERE part_type = 'tool_request'
          AND started_at >= :history_since
        GROUP BY 1
        ORDER BY 1 ASC
        """  # noqa: S608  # QRY-5: only _failed_execution_call_case(), a fixed CASE expression helper, is interpolated
    )
    sub_agents_by_day_sql = sa.text(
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
        """  # noqa: S608  # QRY-5: only the fixed _sub_agent_calls_cte()/_sub_agent_tool_counts_cte() CTE texts are interpolated
    )
    by_tool_sql = _usage_entity_query(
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
    by_sub_agent_sql = _usage_entity_query(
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
        """,  # noqa: S608  # QRY-5: sub_agent_name is the literal COALESCE template above, formatted with the fixed alias "sa"
        source="conversation_parts",
        history_filter="src.part_type = 'sub_agent_request' AND src.started_at >= :history_since",
        timestamp="src.started_at",
        identities={"sub_agent_name": sub_agent_name.format(alias="src")},
        volume="calls",
    )
    usage_by_user_sql = _usage_query(
        """
        SELECT
            user_id,
            CASE
                WHEN MIN(COALESCE(principal_type, 'unknown')) = MAX(COALESCE(principal_type, 'unknown'))
                    THEN MAX(COALESCE(principal_type, 'unknown'))
                ELSE 'mixed'
            END AS principal_type,
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_request_duration_ms
        FROM usage_rows
        GROUP BY COALESCE(user_id, principal_type), user_id
        ORDER BY requests DESC
        LIMIT :top_limit
        """
    )
    conversations_by_user_sql = sa.text(
        """
        SELECT owner_user_id AS user_id, COUNT(*) AS conversations
        FROM conversations
        WHERE owner_user_id IS NOT NULL
          AND created_at >= :history_since
        GROUP BY owner_user_id
        """
    )
    usage_by_agent_sql = _usage_query(
        agent_usage_select(
            """
            COUNT(*) AS requests,
            COALESCE(SUM(CASE WHEN success = FALSE THEN 1 ELSE 0 END), 0) AS failed_requests,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) AS avg_request_duration_ms
            """,
            "requests DESC",
        )
    )
    conversations_by_agent_sql = sa.text(
        """
        SELECT c.agent_id, a.name AS agent_name, COUNT(*) AS conversations
        FROM conversations c
        LEFT JOIN agents a ON a.id = c.agent_id
        WHERE c.created_at >= :history_since
        GROUP BY c.agent_id, a.name
        """
    )
    usage_heatmap_sql = _usage_query(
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
    comparison_queries: list[_UsageMetricQuerySpec] = []
    previous_since = since - timedelta(days=_RANGE_DAYS[range_]) if include_comparison and range_ != "all" else None
    if previous_since is not None:
        previous_headlines_sql = sa.text(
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
                    ("conversations_by_day", conversations_by_day_sql, params, "all"),
                    ("active_users_by_day", active_users_by_day_sql, params, "all"),
                    ("tools_by_day", tools_by_day_sql, params, "all"),
                    ("sub_agents_by_day", sub_agents_by_day_sql, params, "all"),
                    ("feedback_breakdowns", FEEDBACK_BREAKDOWNS, params, "all"),
                    ("by_tool", by_tool_sql, params, "all"),
                    ("by_sub_agent", by_sub_agent_sql, params, "all"),
                    ("usage_by_user", usage_by_user_sql, params, "all"),
                    ("conversations_by_user", conversations_by_user_sql, params, "all"),
                    ("usage_by_agent", usage_by_agent_sql, params, "all"),
                    ("conversations_by_agent", conversations_by_agent_sql, params, "all"),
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
        raise HTTPException(status_code=500, detail="Failed to load usage metrics") from exc
    usage_totals_row, *by_model_rows = metric_rows["request_metrics"]
    conversation_activity_row = metric_rows["conversation_activity"]
    tool_totals_row = metric_rows["tool_totals"]
    latency_totals_row = metric_rows["latency_totals"]
    feedback_totals_row = metric_rows["feedback_totals"]
    usage_by_day_rows = metric_rows["usage_by_day"]
    conversations_by_day_rows = metric_rows["conversations_by_day"]
    active_users_by_day_rows = metric_rows["active_users_by_day"]
    tools_by_day_rows = metric_rows["tools_by_day"]
    sub_agents_by_day_rows = metric_rows["sub_agents_by_day"]
    by_tool_rows = metric_rows["by_tool"]
    by_sub_agent_rows = metric_rows["by_sub_agent"]
    usage_by_user_rows = metric_rows["usage_by_user"]
    conversations_by_user_rows = metric_rows["conversations_by_user"]
    usage_by_agent_rows = metric_rows["usage_by_agent"]
    conversations_by_agent_rows = metric_rows["conversations_by_agent"]
    usage_heatmap_rows = metric_rows["usage_heatmap"]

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
    for row in conversations_by_day_rows:
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.conversations = int(row["conversations"])
    for row in active_users_by_day_rows:
        day = row["day"]
        item = by_day_index.setdefault(day, UsageMetricsByDay(date=day))
        item.active_users = int(row["active_users"])
    for row in tools_by_day_rows:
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
    for row in conversations_by_user_rows:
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
        async with _usage_metric_query_gate(db), db.async_session_factory() as profile_session:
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
    for row in conversations_by_agent_rows:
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
    sql = sa.text(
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
    except (RuntimeError, SQLAlchemyError) as exc:
        logger.error(
            f"Failed to load usage latency stages: {exc}",
            event="usage_latency_stages_query_failed",
            data={"range": range_},
        )
        raise HTTPException(status_code=500, detail="Failed to load usage latency stages") from exc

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


class PromptCompositionDay(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    date: str
    requests: int = Field(ge=0)
    captured_requests: int = Field(ge=0)
    estimated_requests: int = Field(ge=0)
    pending_requests: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    covered_input_tokens: int = Field(ge=0)
    system_tokens: int = Field(ge=0)
    tool_tokens: int = Field(ge=0)
    conversation_tokens: int = Field(ge=0)


class PromptCompositionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    range: RangeLiteral
    by_day: list[PromptCompositionDay]


@router.get("/prompt-composition", response_model=PromptCompositionResponse)
@_bounded_reporting_read
async def get_prompt_composition(
    current_user: Annotated[AuthenticatedPrincipal, Depends(resolve_scoped_budget_principal)],
    range_: Annotated[RangeLiteral, Query(alias="range")] = "7d",
) -> PromptCompositionResponse:
    """Snapshot estimates and their coverage, separate from authoritative provider input counts."""
    from framework.billing.scoped_usage_summary import reporting_scope_predicate
    from framework.budget.providers import tenant_budget_context
    from framework.services.prompt_composition_service import prompt_composition_query

    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for prompt composition."
    )
    context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    entitlement = await _reporting_entitlement(current_user, context)
    predicate, params = reporting_scope_predicate(entitlement, context)
    now = datetime.now(timezone.utc)
    db = await get_database()
    async with _usage_metric_query_gate(db), db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    prompt_composition_query(predicate),
                    {"tenant": current_user.tenant_name, "since": _resolve_since(range_, now), "until": now, **params},
                )
            )
            .mappings()
            .all()
        )
    return PromptCompositionResponse(range=range_, by_day=[PromptCompositionDay(**row) for row in rows])
