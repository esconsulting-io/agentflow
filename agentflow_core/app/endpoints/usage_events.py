"""Paginated usage events, user breakdowns and CSV export."""

from __future__ import annotations

import base64
from collections.abc import Mapping
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
from typing import Any
import uuid

from fastapi import APIRouter, Depends, Query, Response

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.download_headers import download_responses
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.endpoints.usage_models import (
    UsageByModel,
    UsageEvent,
    UsageEventsResponse,
    UsageTotals,
    UsageUserBreakdownResponse,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.billing.usage_cache_metrics import (
    CacheUsageFields,
    UsageRange as RangeLiteral,
    cache_usage_fields as _cache_usage_fields,
    usage_since as _resolve_since,
)
from agentflow_core.billing.usage_report_queries import (
    fetch_report_rows,
    report_query,
    usage_rows_query,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope

router = APIRouter()

logger = get_logger()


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
        raise ApiError(400, ErrorCode.USAGE_CURSOR_INVALID, "Invalid or mismatched usage-events cursor.") from exc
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
    session: DbSession | None = None,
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
    events_sql = report_query(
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
        """  # noqa: S608  # QRY-5[sql-builder]: where_sql is the fixed clause list from _event_filters plus the literal cursor clause; values are bound
    )
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = await fetch_report_rows(scoped, events_sql, params, "all")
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

    totals_sql = usage_rows_query(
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
    by_model_sql = usage_rows_query(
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
    async with session_scope(db, None) as session:
        # Aggregate without GROUP BY returns one row even when the user has no usage rows.
        totals_row = await fetch_report_rows(session, totals_sql, params, "one")
        by_model_rows = await fetch_report_rows(session, by_model_sql, params, "all")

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
