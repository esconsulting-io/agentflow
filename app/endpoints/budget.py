"""Admin endpoints for the per-tenant LLM budget cap.

``GET /api/v1/admin/budget`` returns the resolved tenant cap and the next reset
timestamp.

``PUT /api/v1/admin/budget`` sets ``tenant_cap_usd``. ``null`` clears the
override; a positive value sets a hard cap. The cache is busted on write so
the new value is live on the next LLM call, not after the 60s TTL.

All routes are gated by ``get_current_user`` **and**
``require_tenant_admin_principal``. Both human and machine principals must
carry the explicit ``agentflow:admin`` permission in their verified token.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
import json
from typing import Literal, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.decimal_response import DecimalCompatibilityResponse, ExactDecimal, LegacyDecimal
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.scope_tenant_authorization import require_scope_tenant_mapping
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config import settings as config_settings
from config.settings import LLM_BUDGET_PER_USER
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.effective_policy import resolve_effective_budget_policy
from framework.budget.policy import BudgetCounterRule, BudgetPolicyDocument, registered_counter_rule_types
from framework.budget.policy_store import (
    ActiveBudgetPolicy,
    BudgetPolicyConflictError,
    BudgetPolicyNotProvisionedError,
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
    merge_budget_policy_in_session,
    registered_budget_policy_default,
)
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_current_tenant, get_database
from framework.extensions.budget_context import (
    BudgetReportingEntitlement,
    resolve_budget_context,
    resolve_budget_reporting_entitlement,
    resolve_budget_reporting_subject_labels,
)
from framework.llm.litellm_service import next_month_reset_utc
from framework.plugins.contracts import (
    PluginProviderUnavailableError,
    ScopeOption,
    ScopePath,
    ScopeRef,
    ValidatedScopePathResolver,
)
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry
from framework.services.user_budget_service import list_user_monthly_budgets, set_user_monthly_budget

router = APIRouter(prefix="/admin/budget", tags=["admin-budget"])
_BUDGET_CENT = Decimal("0.01")
_SCOPE_PROVIDER_HEADER = "x-agentflow-scope-provider"
_SCOPE_TYPE_HEADER = "x-agentflow-scope-type"
_SCOPE_ID_HEADER = "x-agentflow-scope-id"
_SCOPE_PATH_HEADER = "x-agentflow-scope-path"


class BudgetMutationMetadata(TypedDict):
    request_id: str | None
    reason: str


def budget_mutation_metadata(
    principal: AuthenticatedPrincipal, http_request: Request, *, reason: str
) -> BudgetMutationMetadata:
    """Bind administrative evidence to the authenticated database context."""
    if get_current_tenant() != principal.tenant_name:
        raise HTTPException(status_code=403, detail="Budget mutation tenant context does not match the principal.")
    request_id = getattr(http_request.state, "request_id", None)
    return {"request_id": request_id if isinstance(request_id, str) and request_id else None, "reason": reason.strip()}


def _scope_path_snapshot(scope_path: ScopePath) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "provider": segment.ref.provider,
            "scopeType": segment.ref.scope_type,
            "scopeId": segment.ref.scope_id,
            "displayName": segment.display_name,
            "description": segment.description,
            "parent": (
                {
                    "provider": segment.parent_ref.provider,
                    "scopeType": segment.parent_ref.scope_type,
                    "scopeId": segment.parent_ref.scope_id,
                }
                if segment.parent_ref is not None
                else None
            ),
            "metadata": dict(segment.metadata),
        }
        for segment in scope_path.segments
    )


def _asserted_scope_path(request: Request, *, provider_id: str) -> list[ScopeRef]:
    """Parse the admin-asserted canonical scope path header, if present.

    The header is advisory: it says which ancestry the caller believes it is
    acting under. It is never trusted directly - the provider directory
    validates it before any budget state is read or written.
    """

    raw = request.headers.get(_SCOPE_PATH_HEADER)
    if not raw or not raw.strip():
        return []
    try:
        decoded = json.loads(raw)
    except ValueError as exc:
        raise ValueError("budget scope path header is not valid JSON") from exc
    if not isinstance(decoded, list) or not decoded:
        raise ValueError("budget scope path header must be a non-empty array")
    refs: list[ScopeRef] = []
    for entry in decoded:
        if not isinstance(entry, dict):
            raise ValueError("budget scope path segments must be objects")
        scope_type = str(entry.get("scopeType") or entry.get("scope_type") or "").strip()
        scope_id = str(entry.get("scopeId") or entry.get("scope_id") or "").strip()
        segment_provider = str(entry.get("provider") or entry.get("provider_id") or provider_id).strip()
        if not scope_type or not scope_id:
            raise ValueError("budget scope path segments require scopeType and scopeId")
        if segment_provider != provider_id:
            raise ValueError("budget scope path segments must use the selected provider")
        refs.append(ScopeRef(provider=provider_id, scope_type=scope_type, scope_id=scope_id))
    return refs


async def _resolve_scoped_budget_principal(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AuthenticatedPrincipal:
    """Bind admin budget reads and writes to the selected canonical scope."""

    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    provider_id = request.headers.get(_SCOPE_PROVIDER_HEADER)
    scope_type = request.headers.get(_SCOPE_TYPE_HEADER)
    scope_id = request.headers.get(_SCOPE_ID_HEADER)
    provided = (provider_id, scope_type, scope_id)
    if all(value is None for value in provided):
        return current_user
    if any(value is None or not value.strip() for value in provided):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Budget scope headers must identify one complete selected scope.",
        )

    provider_id = provider_id.strip()
    configured_provider = config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER.strip()
    if provider_id != configured_provider:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Budget scope provider is not configured for this tenant.",
        )

    scope = ScopeRef(
        provider=provider_id,
        scope_type=scope_type.strip(),
        scope_id=scope_id.strip(),
    )
    plugin_principal = to_plugin_auth_principal(current_user)
    try:
        resolver = plugin_registry.get_scope_resolver(provider_id)
        asserted_path = _asserted_scope_path(request, provider_id=provider_id)
        if asserted_path and isinstance(resolver, ValidatedScopePathResolver):
            # An admin selecting a scope carries no Bridge-asserted ancestry, so
            # validate the ancestry it asserts against the provider directory
            # rather than requiring the principal to already know it.
            if asserted_path[-1] != scope:
                raise ValueError("asserted budget scope path does not end at the requested leaf")
            scope_path = await resolver.resolve_validated_scope_path(
                principal=plugin_principal,
                path=tuple(asserted_path),
            )
        else:
            scope_path = await resolver.resolve_scope_path(principal=plugin_principal, scope=scope)
            if scope_path is None:
                raise ValueError("selected budget scope did not resolve")
            if isinstance(resolver, ValidatedScopePathResolver):
                scope_path = await resolver.resolve_validated_scope_path(
                    principal=plugin_principal,
                    path=tuple(segment.ref for segment in scope_path.segments),
                )
        if scope_path.leaf != scope:
            raise ValueError("selected budget scope did not resolve to the requested leaf")
        await require_scope_tenant_mapping(
            principal=plugin_principal, path=tuple(segment.ref for segment in scope_path.segments)
        )
        budget_context = await resolve_budget_context(
            principal=plugin_principal,
            tenant_name=current_user.tenant_name,
            scope_path=scope_path,
        )
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Budget scope resolution is temporarily unavailable.",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Budget scope is invalid or no longer authorized.",
        ) from exc

    return current_user.model_copy(
        update={
            "runtime_budget_context": budget_context,
            "runtime_provider": provider_id,
            "runtime_scope_path": _scope_path_snapshot(scope_path),
        }
    )


class BudgetResponse(DecimalCompatibilityResponse):
    """Resolved tenant budget cap used by runtime enforcement."""

    tenant_cap_usd: LegacyDecimal = Field(..., description="The monthly cap enforced across the tenant's LLM calls.")
    tenant_cap_usd_exact: ExactDecimal
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")
    reservation_usd: LegacyDecimal | None = Field(
        None,
        description="Deprecated; each concrete provider attempt now reserves its finite maximum cost.",
    )
    reservation_usd_exact: ExactDecimal | None = None
    admission_strategy: str = "maximum_billable_attempt"
    user_budget_enabled: bool
    policy_id: str
    policy_version: int
    policy_lock_version: int
    policy_digest: str
    primary_budget: PrimaryBudgetResponse
    counter_rules: dict[str, BudgetCounterRule]
    available_counter_rule_types: list[dict[str, object]]


class BudgetSubjectResponse(BaseModel):
    provider: str
    subject_type: str
    subject_id: str
    display_name: str | None = None


class PrimaryBudgetResponse(DecimalCompatibilityResponse):
    """Cap state, reported as the parts that make it up.

    Authorized spend is what enforcement compares against the cap, and it is
    more than what has been spent. Reporting only the total leaves a reader
    unable to tell settled cost from capacity that is merely spoken for, which
    is the difference between a budget that is used up and one that is lent out.
    """

    subject: BudgetSubjectResponse
    effective_cap_usd: LegacyDecimal
    effective_cap_usd_exact: ExactDecimal
    recorded_monthly_cost_usd: LegacyDecimal
    recorded_monthly_cost_usd_exact: ExactDecimal
    authorized_monthly_cost_usd: LegacyDecimal
    authorized_monthly_cost_usd_exact: ExactDecimal
    # The components of authorized spend, in the order they are committed:
    # settled cost, cost reserved for calls still in flight, capacity lent to
    # the fast admission path, and capacity held back pending recovery.
    committed_cost_usd: LegacyDecimal
    committed_cost_usd_exact: ExactDecimal
    unsettled_reserved_usd: LegacyDecimal
    unsettled_reserved_usd_exact: ExactDecimal
    outstanding_granted_usd: LegacyDecimal
    outstanding_granted_usd_exact: ExactDecimal
    retained_recovery_usd: LegacyDecimal
    retained_recovery_usd_exact: ExactDecimal
    remaining_usd: LegacyDecimal
    remaining_usd_exact: ExactDecimal
    percent_used: float
    over_limit: bool
    source: dict[str, object]


class BudgetUpdateRequest(BaseModel):
    """Update payload — ``None`` clears the override.

    Positive values override the default. Zero and negative values are
    rejected at the endpoint layer so the UI can surface a validation
    message instead of silently disabling budget enforcement.
    """

    model_config = ConfigDict(extra="forbid")

    tenant_cap_usd: float | None = None
    user_budget_enabled: bool | None = None
    counter_rules: dict[str, BudgetCounterRule] | None = None
    expected_lock_version: int | None = Field(default=None, ge=1)
    reason: str = Field(
        default="Administrative budget update", strict=True, min_length=1, max_length=1000, pattern=r"\S"
    )


class BudgetPolicyTemplateResponse(BaseModel):
    policy_id: str
    version: int
    lock_version: int
    digest: str
    document: BudgetPolicyDocument


class BudgetPolicyTemplateUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_lock_version: int = Field(ge=1)
    document: BudgetPolicyDocument
    reason: str = Field(
        default="Administrative policy update", strict=True, min_length=1, max_length=1000, pattern=r"\S"
    )


class BudgetUsageRollupResponse(DecimalCompatibilityResponse):
    rollup_schema: str
    dimensions: dict[str, str]
    cost_usd: LegacyDecimal
    cost_usd_exact: ExactDecimal
    embedding_cost_usd: LegacyDecimal
    embedding_cost_usd_exact: ExactDecimal
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    requests: int


class BudgetLineageRollupResponse(DecimalCompatibilityResponse):
    provider: str
    subject_type: str
    subject_id: str
    display_name: str | None = None
    direct_cost_usd: LegacyDecimal
    direct_cost_usd_exact: ExactDecimal
    descendant_cost_usd: LegacyDecimal
    descendant_cost_usd_exact: ExactDecimal
    direct_requests: int
    descendant_requests: int


class ReportingBudgetWithoutEnforcement(DecimalCompatibilityResponse):
    """Known accounting identity/spend; no claim about unavailable live capacity."""

    model_config = ConfigDict(extra="forbid")
    subject: BudgetSubjectResponse
    recorded_monthly_cost_usd: LegacyDecimal
    recorded_monthly_cost_usd_exact: ExactDecimal
    enforcement_available: Literal[False] = False
    authority_status: Literal["not_enrolled", "unavailable"]
    enforcement_error: str


class BudgetUsageSummaryResponse(BaseModel):
    since: str
    before: str
    reporting_only: bool = True
    primary_budget: PrimaryBudgetResponse | ReportingBudgetWithoutEnforcement
    rollups: list[BudgetUsageRollupResponse]
    lineage: list[BudgetLineageRollupResponse]


class UserBudgetResponse(DecimalCompatibilityResponse):
    user_id: str
    user_cap_usd: LegacyDecimal = Field(..., description="The monthly cap applied to this user's LLM calls.")
    user_cap_usd_exact: ExactDecimal
    tenant_cap_usd: LegacyDecimal = Field(..., description="The monthly cap shared by all users in the tenant.")
    tenant_cap_usd_exact: ExactDecimal
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")


class UserBudgetListResponse(BaseModel):
    users: list[UserBudgetResponse]


class UserBudgetQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_ids: list[str] | None = Field(None, description="User ids to resolve. Omit to return configured overrides.")
    limit: int = Field(500, ge=1, le=500)


class UserBudgetUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    user_cap_usd: float | None
    reason: str = Field(
        default="Administrative user budget update", strict=True, min_length=1, max_length=1000, pattern=r"\S"
    )


def _validate_cap(cap_usd: float | None) -> float | None:
    if cap_usd is None:
        return None
    try:
        value = Decimal(str(cap_usd))
    except (InvalidOperation, ValueError):
        value = Decimal("NaN")
    if not value.is_finite() or value < _BUDGET_CENT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cap_usd must be at least 0.01 when provided (use null to clear).",
        )
    return float(value.quantize(_BUDGET_CENT, rounding=ROUND_HALF_UP))


def _validate_user_id_for_request(user_id: str) -> str:
    if not user_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="user_id is required.")
    if user_id != user_id.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id must not contain leading or trailing whitespace.",
        )
    return user_id


def _enabled_guardrails(current_user: AuthenticatedPrincipal) -> set[str]:
    context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    return set(context.enabled_guardrail_kinds)


def _require_user_budget_capability(current_user: AuthenticatedPrincipal) -> None:
    if "user" not in _enabled_guardrails(current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User budgets are not available.")


def _runtime_scope_path(current_user: AuthenticatedPrincipal) -> ScopePath | None:
    if not current_user.runtime_scope_path:
        return None
    segments: list[ScopeOption] = []
    for raw in current_user.runtime_scope_path:
        parent = raw.get("parent")
        parent_ref = (
            ScopeRef(
                provider=str(parent["provider"]),
                scope_type=str(parent["scopeType"]),
                scope_id=str(parent["scopeId"]),
            )
            if isinstance(parent, dict)
            else None
        )
        segments.append(
            ScopeOption(
                ref=ScopeRef(
                    provider=str(raw["provider"]),
                    scope_type=str(raw["scopeType"]),
                    scope_id=str(raw["scopeId"]),
                ),
                display_name=str(raw["displayName"]),
                description=(str(raw["description"]) if raw.get("description") else None),
                parent_ref=parent_ref,
                metadata=(dict(raw["metadata"]) if isinstance(raw.get("metadata"), dict) else {}),
            )
        )
    return ScopePath(segments=tuple(segments))


async def _active_policy(session: object, policy_id: str) -> ActiveBudgetPolicy:
    try:
        return await get_active_budget_policy_in_session(session, policy_id=policy_id)
    except BudgetPolicyNotProvisionedError:
        return await ensure_budget_policy_in_session(
            session,
            policy_id=policy_id,
            default_document=registered_budget_policy_default(policy_id),
        )


async def _current_budget_payload(current_user: AuthenticatedPrincipal) -> BudgetResponse:
    budget_context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            active = await get_active_budget_policy_in_session(session, policy_id=budget_context.policy_template_id)
        except BudgetPolicyNotProvisionedError as exc:
            raise HTTPException(
                status_code=503,
                detail="Budget policy is awaiting provisioning; admission is unavailable.",
                headers={"Retry-After": "30"},
            ) from exc
        effective = resolve_effective_budget_policy(
            budget_context=budget_context,
            active_template=active,
        )
        await session.commit()
    cap = effective.document.monthly_cap_usd
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_runtime import AuthorityNotEnrolled, load_runtime_fence, runtime_authority

    try:
        fence = await load_runtime_fence(
            db.async_session_factory, context=budget_context, instant=datetime.now(timezone.utc)
        )
        if fence.cap_usd != cap:
            raise AuthorityUnavailable("Saved budget policy is awaiting admission synchronization")
        admission = await runtime_authority().read(fence)
    except AuthorityNotEnrolled as exc:
        raise HTTPException(
            status_code=503, detail=str(exc), headers={"X-Budget-Authority-Status": "not_enrolled"}
        ) from exc
    except AuthorityUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "30"}) from exc
    committed = admission.settled_usd
    unsettled_reserved = admission.reserved_usd
    authorized = committed + unsettled_reserved
    remaining = max(cap - authorized, Decimal("0"))
    over_limit = authorized > cap
    enabled_guardrails = _enabled_guardrails(current_user)
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return BudgetResponse(
        tenant_cap_usd=cap,
        period_resets_at=reset_iso,
        reservation_usd=None,
        user_budget_enabled=active.document.user_budget_enabled and "user" in enabled_guardrails,
        policy_id=active.policy_id,
        policy_version=effective.template_version,
        policy_lock_version=active.lock_version,
        policy_digest=effective.digest,
        counter_rules={
            key: rule
            for key, rule in effective.document.counter_rules.items()
            if rule.counter_kind != "team" or "team" in enabled_guardrails
        },
        available_counter_rule_types=[
            item
            for item in registered_counter_rule_types()
            if item["counter_kind"] != "team" or "team" in enabled_guardrails
        ],
        primary_budget=PrimaryBudgetResponse(
            subject=BudgetSubjectResponse(
                provider=budget_context.funder_subject.provider,
                subject_type=budget_context.funder_subject.subject_type,
                subject_id=budget_context.funder_subject.subject_id,
                display_name=budget_context.funder_subject.display_name,
            ),
            effective_cap_usd=cap,
            recorded_monthly_cost_usd=committed,
            authorized_monthly_cost_usd=authorized,
            committed_cost_usd=committed,
            unsettled_reserved_usd=unsettled_reserved,
            outstanding_granted_usd=Decimal("0"),
            retained_recovery_usd=Decimal("0"),
            remaining_usd=remaining,
            percent_used=float(authorized / cap * 100) if cap > 0 else 100.0,
            over_limit=over_limit,
            source=effective.source,
        ),
    )


async def _user_budget_payload(
    user_id: str,
    user_override_usd: float | None,
    *,
    tenant_cap_usd: float,
    user_default_usd: Decimal | None,
) -> UserBudgetResponse:
    user_cap = user_override_usd if user_override_usd is not None else user_default_usd
    if user_cap is None:
        user_cap = LLM_BUDGET_PER_USER  # Display-only default while user budgets are disabled.
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return UserBudgetResponse(
        user_id=user_id,
        user_cap_usd=user_cap,
        tenant_cap_usd=tenant_cap_usd,
        period_resets_at=reset_iso,
    )


@router.post("/prepare", response_model=BudgetResponse)
async def prepare_budget(
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetResponse:
    """Prepare only the selected funder for ordinary budget management.

    This explicit mutation shares chat's first-use barriers. Existing accounting,
    rebuilding authorities and lost Redis state still require recovery. Budget
    GETs remain read-only; callers can safely retry this operation after a save
    or when opening a scope in a new month, without sending a paid request.
    """
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_first_use import ensure_runtime_fence
    from framework.budget.funder_policy_changes import finish_context_policy_change
    from framework.budget.funder_runtime import runtime_authority

    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    if get_current_tenant() != current_user.tenant_name:
        raise HTTPException(status_code=403, detail="Budget mutation tenant context does not match the principal.")
    context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    db = await get_database()
    try:
        authority = runtime_authority()
        await finish_context_policy_change(db.async_session_factory, authority, context)
        await ensure_runtime_fence(
            db.async_session_factory, authority, context=context, instant=datetime.now(timezone.utc)
        )
    except AuthorityUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "30"}) from exc
    return await _current_budget_payload(current_user)


@router.get("", response_model=BudgetResponse)
async def get_budget(
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetResponse:
    """Return the resolved tenant cap."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    return await _current_budget_payload(current_user)


@router.put("", response_model=BudgetResponse)
async def update_budget(
    request: BudgetUpdateRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetResponse:
    """Upsert the per-tenant budget override.

    ``tenant_cap_usd=None`` clears the override so the default
    applies again. Any finite positive value sets a hard cap. Zero and
    negative values are rejected — a zero cap effectively bricks the
    tenant's LLM traffic, and if an admin really wants that they can
    lower to the smallest sensible positive value instead.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    audit = budget_mutation_metadata(current_user, http_request, reason=request.reason)
    budget_context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    enabled_guardrails = _enabled_guardrails(current_user)
    update_fields: dict[str, object] = {}
    if "tenant_cap_usd" in request.model_fields_set:
        cap = _validate_cap(request.tenant_cap_usd)
        update_fields["monthly_cap_usd"] = (
            registered_budget_policy_default(budget_context.policy_template_id).monthly_cap_usd if cap is None else cap
        )
    if "user_budget_enabled" in request.model_fields_set:
        if "user" not in enabled_guardrails:
            raise HTTPException(status_code=400, detail="User budgets are not supported.")
        if request.user_budget_enabled is None:
            raise HTTPException(status_code=400, detail="user_budget_enabled must be true or false.")
        update_fields["user_budget_enabled"] = request.user_budget_enabled
    if "counter_rules" in request.model_fields_set:
        if request.counter_rules is None:
            raise HTTPException(status_code=400, detail="counter_rules must be an object.")
        if "team" not in enabled_guardrails and any(
            rule.counter_kind == "team" for rule in request.counter_rules.values()
        ):
            raise HTTPException(status_code=400, detail="Team budgets are not supported.")
        update_fields["counter_rules"] = request.counter_rules
    if update_fields:
        db = await get_database()
        async with db.async_session_factory() as session:
            active = await _active_policy(session, budget_context.policy_template_id)
            next_document = BudgetPolicyDocument.model_validate(
                {**active.document.model_dump(mode="python"), **update_fields}
            )
            try:
                if request.expected_lock_version is None:
                    await merge_budget_policy_in_session(
                        session,
                        policy_id=active.policy_id,
                        update=lambda current: BudgetPolicyDocument.model_validate(
                            {**current.model_dump(mode="python"), **update_fields}
                        ),
                        updated_by_user_id=current_user.user_id,
                        **audit,
                    )
                else:
                    await append_budget_policy_version_in_session(
                        session,
                        policy_id=active.policy_id,
                        document=next_document,
                        expected_lock_version=request.expected_lock_version,
                        updated_by_user_id=current_user.user_id,
                        **audit,
                    )
                await session.commit()
            except BudgetPolicyConflictError as exc:
                await session.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        from framework.budget.funder_authority import AuthorityUnavailable
        from framework.budget.funder_policy_changes import finish_context_policy_change
        from framework.budget.funder_runtime import runtime_authority

        try:
            await finish_context_policy_change(db.async_session_factory, runtime_authority(), budget_context)
        except AuthorityUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail="Budget policy saved; admission synchronization is pending automatic retry.",
                headers={"Retry-After": "30"},
            ) from exc
    return await _current_budget_payload(current_user)


def _template_response(active: ActiveBudgetPolicy) -> BudgetPolicyTemplateResponse:
    return BudgetPolicyTemplateResponse(
        policy_id=active.policy_id,
        version=active.version,
        lock_version=active.lock_version,
        digest=active.digest,
        document=active.document,
    )


@router.get("/templates/{policy_id}", response_model=BudgetPolicyTemplateResponse)
async def get_budget_policy_template(
    policy_id: str,
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetPolicyTemplateResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    db = await get_database()
    try:
        async with db.async_session_factory() as session:
            active = await _active_policy(session, policy_id)
            await session.commit()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _template_response(active)


@router.put("/templates/{policy_id}", response_model=BudgetPolicyTemplateResponse)
async def put_budget_policy_template(
    policy_id: str,
    request: BudgetPolicyTemplateUpdateRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetPolicyTemplateResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    audit = budget_mutation_metadata(current_user, http_request, reason=request.reason)
    enabled_guardrails = _enabled_guardrails(current_user)
    if "user" not in enabled_guardrails and request.document.user_budget_enabled:
        raise HTTPException(status_code=400, detail="User budgets are not supported.")
    if "team" not in enabled_guardrails and any(
        rule.counter_kind == "team" for rule in request.document.counter_rules.values()
    ):
        raise HTTPException(status_code=400, detail="Team budgets are not supported.")
    db = await get_database()
    try:
        async with db.async_session_factory() as session:
            await _active_policy(session, policy_id)
            active = await append_budget_policy_version_in_session(
                session,
                policy_id=policy_id,
                document=request.document,
                expected_lock_version=request.expected_lock_version,
                updated_by_user_id=current_user.user_id,
                **audit,
            )
            await session.commit()
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BudgetPolicyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _template_response(active)


async def _reporting_entitlement(
    current_user: AuthenticatedPrincipal, budget_context: BudgetContext
) -> BudgetReportingEntitlement:
    try:
        scope_path = _runtime_scope_path(current_user)
        return await resolve_budget_reporting_entitlement(
            principal=to_plugin_auth_principal(current_user),
            tenant_name=current_user.tenant_name,
            scope_path=scope_path,
            budget_context=budget_context,
        )
    except PluginProviderUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Budget reporting authorization is temporarily unavailable.",
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Budget reporting scope is invalid or no longer authorized.",
        ) from exc


@router.get("/usage", response_model=BudgetUsageSummaryResponse)
async def get_budget_usage(
    days: int = Query(30, ge=1, le=365),
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> BudgetUsageSummaryResponse:
    """Return entitlement-filtered analytical rollups beside the live hard-stop state."""
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for budget usage reports."
    )
    budget_context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    entitlement = await _reporting_entitlement(current_user, budget_context)
    from framework.billing.scoped_usage_summary import ReportingCoverageUnavailable, load_scoped_usage_summary

    now = datetime.now(timezone.utc)
    before = now.date() + timedelta(days=1)
    since = before - timedelta(days=days)
    db = await get_database()
    try:
        async with asyncio.timeout(15), db.async_session_factory() as session:
            rollups, lineage, funded_cost = await load_scoped_usage_summary(
                session,
                tenant=current_user.tenant_name,
                since=since,
                now=now,
                entitlement=entitlement,
                context=budget_context,
            )
    except ReportingCoverageUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "30"}) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504, detail="Cost reporting is taking too long. Please retry.", headers={"Retry-After": "30"}
        ) from exc
    lineage_subjects = tuple(
        BudgetSubject(
            provider=row.provider,
            subjectType=row.subject_type,
            subjectId=row.subject_id,
        )
        for row in lineage
    )
    try:
        labeled_lineage_subjects = await resolve_budget_reporting_subject_labels(
            principal=to_plugin_auth_principal(current_user),
            tenant_name=current_user.tenant_name,
            budget_context=budget_context,
            subjects=lineage_subjects,
        )
    except PluginProviderUnavailableError:
        # Labels are presentation metadata, never an authorization source.
        # Preserve the immutable IDs when the external directory is unavailable.
        labeled_lineage_subjects = lineage_subjects
    display_names = {subject.identity_key: subject.display_name for subject in labeled_lineage_subjects}
    try:
        budget = await _current_budget_payload(current_user)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        # Entitlement and reporting coverage have already succeeded. A missing
        # live authority must not erase those authorized accounting results.
        # Do not invent a cap, remaining balance, or in-flight reservation state.
        subject = budget_context.funder_subject
        primary_budget = ReportingBudgetWithoutEnforcement(
            subject=BudgetSubjectResponse(
                provider=subject.provider,
                subject_type=subject.subject_type,
                subject_id=subject.subject_id,
                display_name=subject.display_name,
            ),
            recorded_monthly_cost_usd=funded_cost,
            recorded_monthly_cost_usd_exact=funded_cost,
            enforcement_error=str(exc.detail),
            authority_status=(
                "not_enrolled"
                if exc.headers is not None and exc.headers.get("X-Budget-Authority-Status") == "not_enrolled"
                else "unavailable"
            ),
        )
    else:
        primary_budget = budget.primary_budget
        # Recorded spend comes from accounting evidence, not enforcement balances.
        primary_budget.recorded_monthly_cost_usd = funded_cost
        primary_budget.recorded_monthly_cost_usd_exact = funded_cost
    return BudgetUsageSummaryResponse(
        since=since.isoformat(),
        before=before.isoformat(),
        primary_budget=primary_budget,
        rollups=[
            BudgetUsageRollupResponse(
                rollup_schema=row.rollup_schema,
                dimensions=dict(row.dimensions),
                cost_usd=row.total_cost_usd,
                embedding_cost_usd=row.embedding_cost_usd,
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cached_tokens=row.cached_tokens,
                cache_write_tokens=row.cache_write_tokens,
                reasoning_tokens=row.reasoning_tokens,
                requests=row.request_count,
            )
            for row in rollups
        ],
        lineage=[
            BudgetLineageRollupResponse(
                provider=row.provider,
                subject_type=row.subject_type,
                subject_id=row.subject_id,
                display_name=display_names.get((row.provider, row.subject_type, row.subject_id)),
                direct_cost_usd=row.direct_cost_usd,
                descendant_cost_usd=row.descendant_cost_usd,
                direct_requests=row.direct_requests,
                descendant_requests=row.descendant_requests,
            )
            for row in lineage
        ],
    )


@router.get("/users", response_model=UserBudgetListResponse)
async def list_user_budgets(
    user_id: list[str] | None = Query(None, description="Repeatable user id filter."),
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> UserBudgetListResponse:
    """Return the resolved tenant and user caps for requested users."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    _require_user_budget_capability(current_user)
    validated_user_ids = [_validate_user_id_for_request(value) for value in user_id] if user_id else None
    return await _list_user_budgets_payload(current_user, validated_user_ids)


@router.post("/users/query", response_model=UserBudgetListResponse)
async def query_user_budgets(
    request: UserBudgetQueryRequest,
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> UserBudgetListResponse:
    """Return per-user budget caps using a JSON body for large tenant user sets."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    _require_user_budget_capability(current_user)
    validated_user_ids = (
        [_validate_user_id_for_request(value) for value in request.user_ids] if request.user_ids is not None else None
    )
    return await _list_user_budgets_payload(current_user, validated_user_ids, limit=request.limit)


async def _list_user_budgets_payload(
    current_user: AuthenticatedPrincipal,
    validated_user_ids: list[str] | None,
    *,
    limit: int = 500,
) -> UserBudgetListResponse:
    values = await list_user_monthly_budgets(validated_user_ids, limit=limit)
    if not values:
        return UserBudgetListResponse(users=[])

    budget_context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    db = await get_database()
    async with db.async_session_factory() as session:
        active = await _active_policy(session, budget_context.policy_template_id)
        effective = resolve_effective_budget_policy(
            budget_context=budget_context,
            active_template=active,
        )
        await session.commit()
    tenant_cap = float(effective.document.monthly_cap_usd)
    users: list[UserBudgetResponse] = []
    for resolved_user_id, monthly_budget in values.items():
        users.append(
            await _user_budget_payload(
                resolved_user_id,
                monthly_budget,
                tenant_cap_usd=tenant_cap,
                user_default_usd=effective.document.user_monthly_cap_usd,
            )
        )
    return UserBudgetListResponse(users=users)


@router.put("/users", response_model=UserBudgetResponse)
async def update_user_budget(
    request: UserBudgetUpdateRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal = Depends(_resolve_scoped_budget_principal),
) -> UserBudgetResponse:
    """Upsert a user's monthly LLM budget override."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    audit = budget_mutation_metadata(current_user, http_request, reason=request.reason)
    _require_user_budget_capability(current_user)
    user_id = _validate_user_id_for_request(request.user_id)
    user_cap_usd = _validate_cap(request.user_cap_usd)
    monthly_budget = await set_user_monthly_budget(
        user_id,
        user_cap_usd,
        updated_by=current_user.user_id,
        **audit,
    )
    budget_context = current_user.runtime_budget_context or tenant_budget_context(current_user.tenant_name)
    db = await get_database()
    async with db.async_session_factory() as session:
        active = await _active_policy(session, budget_context.policy_template_id)
        effective = resolve_effective_budget_policy(
            budget_context=budget_context,
            active_template=active,
        )
        await session.commit()
    return await _user_budget_payload(
        user_id,
        monthly_budget,
        tenant_cap_usd=float(effective.document.monthly_cap_usd),
        user_default_usd=effective.document.user_monthly_cap_usd,
    )
