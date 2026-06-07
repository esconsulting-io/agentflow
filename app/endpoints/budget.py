"""Admin endpoints for the per-tenant LLM budget cap.

``GET /api/v1/admin/budget`` returns the DB-stored override (``None`` means
"inherit env default"), the effective cap that's actually enforced, and the
next reset timestamp.

``PUT /api/v1/admin/budget`` upserts the override. ``monthly_budget_usd=null``
clears the override; a positive value sets a hard cap. The cache is busted
on write so the new value is live on the next LLM call, not after the 60s
TTL.

All routes are gated by ``get_current_user`` **and** ``require_tenant_admin_principal``:
the latter accepts trusted auth-service user-exchange tokens with
``agentflow:admin``, checks the Syncly product ``users`` table
(``permissionType == "admin"``) for legacy user principals, and uses the
explicit ``agentflow:admin`` scope for machine principals.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import LLM_BUDGET_PER_USER, LLM_BUDGET_RESERVATION_USD
from framework.llm.litellm_service import get_user_spend, get_user_spends, next_month_reset_utc
from framework.services.tenant_config_service import (
    get_effective_monthly_budget,
    get_tenant_monthly_budget,
    set_tenant_monthly_budget,
)
from framework.services.user_budget_service import list_user_monthly_budgets, set_user_monthly_budget

router = APIRouter(prefix="/admin/budget", tags=["admin-budget"])
_BUDGET_CENT = Decimal("0.01")


class BudgetResponse(BaseModel):
    """Admin budget payload.

    ``monthly_budget_usd`` is the DB value (``None`` = inherit env
    fallback); ``effective_monthly_budget_usd`` is what ``check_and_reserve_tenant_capacity``
    actually enforces. The two only differ when the override is unset.
    """

    monthly_budget_usd: float | None = Field(
        ..., description="Per-tenant override; null means the env fallback is in effect."
    )
    effective_monthly_budget_usd: float = Field(
        ..., description="The cap actually enforced on LLM calls (override or env fallback)."
    )
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")
    enforcement_mode: Literal["reserved_soft_cap"] = Field(
        "reserved_soft_cap", description="How runtime budget enforcement is applied."
    )
    reservation_usd: float = Field(..., description="Preflight reservation applied to each in-flight LLM call.")


class BudgetUpdateRequest(BaseModel):
    """Update payload — ``None`` clears the override.

    Positive values override the env default. Zero and negative values are
    rejected at the endpoint layer so the UI can surface a validation
    message instead of silently disabling budget enforcement.
    """

    monthly_budget_usd: float | None


class UserBudgetResponse(BaseModel):
    user_id: str
    monthly_budget_usd: float | None = Field(
        ..., description="Per-user override; null means the env fallback is in effect."
    )
    effective_monthly_budget_usd: float = Field(..., description="The cap actually enforced on this user's LLM calls.")
    current_spend_usd: float = Field(..., description="Current-month user spend from the live budget counter.")
    remaining_usd: float = Field(..., description="Remaining current-month budget for this user.")
    percent_used: float = Field(..., description="Current-month spend as a percent of the effective cap.")
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")


class UserBudgetListResponse(BaseModel):
    users: list[UserBudgetResponse]


class UserBudgetQueryRequest(BaseModel):
    user_ids: list[str] | None = Field(None, description="User ids to resolve. Omit to return configured overrides.")
    limit: int = Field(500, ge=1, le=500)


class UserBudgetUpdateRequest(BaseModel):
    user_id: str
    monthly_budget_usd: float | None


def _normalize_monthly_budget(monthly_budget_usd: float | None) -> float | None:
    if monthly_budget_usd is None:
        return None
    try:
        value = Decimal(str(monthly_budget_usd))
    except (InvalidOperation, ValueError):
        value = Decimal("NaN")
    if not value.is_finite() or value < _BUDGET_CENT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="monthly_budget_usd must be at least 0.01 when provided (use null to clear).",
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


async def _current_budget_payload() -> BudgetResponse:
    override = await get_tenant_monthly_budget()
    effective = await get_effective_monthly_budget()
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return BudgetResponse(
        monthly_budget_usd=override,
        effective_monthly_budget_usd=effective,
        period_resets_at=reset_iso,
        reservation_usd=max(LLM_BUDGET_RESERVATION_USD, 0.0),
    )


async def _user_budget_payload(
    tenant_name: str,
    user_id: str,
    monthly_budget_usd: float | None,
    *,
    tenant_budget_usd: float | None = None,
    current_spend: float | None = None,
) -> UserBudgetResponse:
    user_budget = monthly_budget_usd if monthly_budget_usd is not None else LLM_BUDGET_PER_USER
    tenant_budget = tenant_budget_usd if tenant_budget_usd is not None else await get_effective_monthly_budget()
    effective = min(user_budget, tenant_budget)
    resolved_current_spend = current_spend if current_spend is not None else await get_user_spend(tenant_name, user_id)
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return UserBudgetResponse(
        user_id=user_id,
        monthly_budget_usd=monthly_budget_usd,
        effective_monthly_budget_usd=effective,
        current_spend_usd=resolved_current_spend,
        remaining_usd=max(effective - resolved_current_spend, 0.0),
        percent_used=(resolved_current_spend / effective * 100.0) if effective > 0 else 0.0,
        period_resets_at=reset_iso,
    )


@router.get("", response_model=BudgetResponse)
async def get_budget(
    current_user: Auth0User = Depends(get_current_user),
) -> BudgetResponse:
    """Return the current per-tenant budget override + effective cap."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    return await _current_budget_payload()


@router.put("", response_model=BudgetResponse)
async def update_budget(
    request: BudgetUpdateRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> BudgetResponse:
    """Upsert the per-tenant budget override.

    ``monthly_budget_usd=None`` clears the override so the env fallback
    applies again. Any finite positive value sets a hard cap. Zero and
    negative values are rejected — a zero cap effectively bricks the
    tenant's LLM traffic, and if an admin really wants that they can
    lower to the smallest sensible positive value instead.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    monthly_budget_usd = _normalize_monthly_budget(request.monthly_budget_usd)
    await set_tenant_monthly_budget(
        monthly_budget_usd,
        updated_by=current_user.auth0_user_id,
    )
    return await _current_budget_payload()


@router.get("/users", response_model=UserBudgetListResponse)
async def list_user_budgets(
    user_id: list[str] | None = Query(None, description="Repeatable user id filter."),
    current_user: Auth0User = Depends(get_current_user),
) -> UserBudgetListResponse:
    """Return per-user budget caps for requested users or configured users."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    normalized_user_ids = [_validate_user_id_for_request(value) for value in user_id] if user_id else None
    return await _list_user_budgets_payload(current_user, normalized_user_ids)


@router.post("/users/query", response_model=UserBudgetListResponse)
async def query_user_budgets(
    request: UserBudgetQueryRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> UserBudgetListResponse:
    """Return per-user budget caps using a JSON body for large tenant user sets."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    normalized_user_ids = (
        [_validate_user_id_for_request(value) for value in request.user_ids] if request.user_ids is not None else None
    )
    return await _list_user_budgets_payload(current_user, normalized_user_ids, limit=request.limit)


async def _list_user_budgets_payload(
    current_user: Auth0User,
    normalized_user_ids: list[str] | None,
    *,
    limit: int = 500,
) -> UserBudgetListResponse:
    values = await list_user_monthly_budgets(normalized_user_ids, limit=limit)
    if not values:
        return UserBudgetListResponse(users=[])

    resolved_user_ids = list(values)
    tenant_budget = await get_effective_monthly_budget()
    user_spends = await get_user_spends(current_user.tenant_name, resolved_user_ids)
    users: list[UserBudgetResponse] = []
    for resolved_user_id, monthly_budget in values.items():
        users.append(
            await _user_budget_payload(
                current_user.tenant_name,
                resolved_user_id,
                monthly_budget,
                tenant_budget_usd=tenant_budget,
                current_spend=user_spends.get(resolved_user_id, 0.0),
            )
        )
    return UserBudgetListResponse(users=users)


@router.put("/users", response_model=UserBudgetResponse)
async def update_user_budget(
    request: UserBudgetUpdateRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> UserBudgetResponse:
    """Upsert a user's monthly LLM budget override."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    user_id = _validate_user_id_for_request(request.user_id)
    monthly_budget_usd = _normalize_monthly_budget(request.monthly_budget_usd)
    monthly_budget = await set_user_monthly_budget(
        user_id,
        monthly_budget_usd,
        updated_by=current_user.auth0_user_id,
    )
    return await _user_budget_payload(current_user.tenant_name, user_id, monthly_budget)
