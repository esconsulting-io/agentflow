"""Scoped caching reads require both current access and recorded ancestry."""

import asyncio
from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.scope_selection import resolve_admin_scope_selection
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.scope_headers import (
    AGENTFLOW_SCOPE_ID_HEADER,
    AGENTFLOW_SCOPE_PATH_HEADER,
    AGENTFLOW_SCOPE_PROVIDER_HEADER,
    AGENTFLOW_SCOPE_TYPE_HEADER,
)
from agentflow_core.billing.scoped_cache_report import ScopedCacheReport, load_scoped_cache_report
from agentflow_core.billing.scoped_usage_summary import ReportingCoverageUnavailable
from agentflow_core.billing.usage_cache_metrics import UsageRange
from agentflow_core.budget.contributed_context import resolve_budget_context
from agentflow_core.budget.contributions import scoped_cache_recorded_since
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import verified_scope_path
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopePath

router = APIRouter(prefix="/admin/usage", tags=["admin-usage"])
_PRIVATE = {"Cache-Control": "private, no-store"}
_RETRY = {**_PRIVATE, "Retry-After": "30"}


class CacheUsageNotRecordedReason(StrEnum):
    UNDECLARED = "undeclared"
    FUTURE = "future"
    INCOMPATIBLE = "incompatible"


class CacheUsageNotRecorded(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["not_recorded"]
    reason: CacheUsageNotRecordedReason
    covered_since: date | None


async def _report_path(request: Request, principal: AuthenticatedPrincipal) -> ScopePath:
    selection = await resolve_admin_scope_selection(
        request,
        principal,
        scope_label="Caching",
        strict_path=True,
        admin_detail="Tenant admin permission required for caching reports.",
    )
    headers = (
        AGENTFLOW_SCOPE_PROVIDER_HEADER,
        AGENTFLOW_SCOPE_TYPE_HEADER,
        AGENTFLOW_SCOPE_ID_HEADER,
        AGENTFLOW_SCOPE_PATH_HEADER,
    )
    if selection is None or any(len(request.headers.getlist(key)) > 1 for key in headers):
        raise ApiError(403, ErrorCode.SELECTED_SCOPE_DENIED, "Select one authorized scope.")
    path = selection[1]
    refs = tuple(segment.ref for segment in path.segments)
    if len(set(refs)) != len(refs) or get_current_tenant() != principal.tenant_name:
        raise ApiError(403, ErrorCode.SELECTED_SCOPE_DENIED, "Invalid caching scope.")
    if principal.is_runtime_session:
        try:
            prefix = verified_scope_path(principal)
        except (KeyError, TypeError, ValueError):
            prefix = ()
        if not prefix or refs[: len(prefix)] != prefix:
            raise ApiError(403, ErrorCode.SCOPE_SESSION_HIERARCHY_FORBIDDEN, "Caching scope is outside this session.")
    return path


@router.get("/cache-reports", response_model=ScopedCacheReport | CacheUsageNotRecorded)
async def get_scoped_cache_report(
    request: Request,
    response: Response,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    range_: Annotated[UsageRange, Query(alias="range")] = "30d",
) -> ScopedCacheReport | CacheUsageNotRecorded:
    """Read one verified scope. Only undeclared coverage permits a legacy report lookup."""
    response.headers.update(_PRIVATE)
    try:
        path = await _report_path(request, principal)
    except ApiError as exc:
        exc.headers = {**(exc.headers or {}), **_PRIVATE}
        raise
    scope = path.leaf
    tenant = principal.tenant_name
    start = scoped_cache_recorded_since(scope.provider)
    now = datetime.now(timezone.utc)
    if start is None or start > now.date():
        return CacheUsageNotRecorded(
            status="not_recorded",
            reason=CacheUsageNotRecordedReason.UNDECLARED if start is None else CacheUsageNotRecordedReason.FUTURE,
            covered_since=start,
        )
    try:
        async with asyncio.timeout(15):
            context = await resolve_budget_context(
                principal=to_plugin_auth_principal(principal), tenant_name=tenant, scope_path=path
            )
    except TimeoutError as exc:
        raise ApiError(504, ErrorCode.COST_REPORT_TIMEOUT, "Caching context timed out.", headers=_RETRY) from exc
    except Exception as exc:  # noqa: BLE001 - provider failures must never select a fallback report
        raise ApiError(503, ErrorCode.BUDGET_SCOPE_UNAVAILABLE, "Caching context unavailable.", headers=_RETRY) from exc

    expected = tenant_budget_context(tenant).effective_attribution_subject
    if context.effective_attribution_subject.identity_key != expected.identity_key or not any(
        item.identity_key == (scope.provider, scope.scope_type, scope.scope_id) for item in context.reporting_lineage
    ):
        return CacheUsageNotRecorded(
            status="not_recorded", reason=CacheUsageNotRecordedReason.INCOMPATIBLE, covered_since=start
        )
    try:
        return await load_scoped_cache_report(tenant=tenant, scope=scope, range_=range_, covered_since=start, now=now)
    except ReportingCoverageUnavailable as exc:
        raise ApiError(
            503, ErrorCode.USAGE_SUMMARY_REFRESHING, "Caching data is refreshing. Please retry.", headers=_RETRY
        ) from exc
    except TimeoutError as exc:
        raise ApiError(
            504, ErrorCode.COST_REPORT_TIMEOUT, "Caching data is taking too long. Please retry.", headers=_RETRY
        ) from exc
