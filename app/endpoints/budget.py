"""Admin endpoints for the per-tenant LLM budget cap.

``GET /api/v1/admin/budget`` returns the resolved tenant cap and the next reset
timestamp.

``PUT /api/v1/admin/budget`` sets ``tenant_cap_usd``. ``null`` clears the
override; a positive value sets a hard cap. The cache is busted on write so
the new value is live on the next LLM call, not after the 60s TTL.

All routes are gated by ``get_current_user`` **and** ``require_tenant_admin_principal``:
the latter accepts trusted auth-service user-exchange tokens with
``agentflow:admin``, checks the Syncly product ``users`` table
(``permissionType == "admin"``) for human user principals, and uses the
explicit ``agentflow:admin`` scope for machine principals.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import LLM_BUDGET_PER_USER, LLM_BUDGET_RESERVATION_USD
from framework.llm.litellm_service import next_month_reset_utc
from framework.services.tenant_config_service import (
    get_tenant_monthly_cap,
    set_tenant_monthly_budget,
)
from framework.services.user_budget_service import list_user_monthly_budgets, set_user_monthly_budget

router = APIRouter(prefix="/admin/budget", tags=["admin-budget"])
_BUDGET_CENT = Decimal("0.01")


class BudgetResponse(BaseModel):
    """Resolved tenant budget cap used by runtime enforcement."""

    tenant_cap_usd: float = Field(..., description="The monthly cap enforced across the tenant's LLM calls.")
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")
    reservation_usd: float = Field(..., description="Preflight reservation applied to each in-flight LLM call.")


class BudgetUpdateRequest(BaseModel):
    """Update payload — ``None`` clears the override.

    Positive values override the default. Zero and negative values are
    rejected at the endpoint layer so the UI can surface a validation
    message instead of silently disabling budget enforcement.
    """

    model_config = ConfigDict(extra="forbid")

    tenant_cap_usd: float | None


class UserBudgetResponse(BaseModel):
    user_id: str
    user_cap_usd: float = Field(..., description="The monthly cap applied to this user's LLM calls.")
    tenant_cap_usd: float = Field(..., description="The monthly cap shared by all users in the tenant.")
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


async def _current_budget_payload() -> BudgetResponse:
    tenant_cap = await get_tenant_monthly_cap()
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return BudgetResponse(
        tenant_cap_usd=tenant_cap,
        period_resets_at=reset_iso,
        reservation_usd=max(LLM_BUDGET_RESERVATION_USD, 0.0),
    )


async def _user_budget_payload(
    user_id: str,
    user_override_usd: float | None,
    *,
    tenant_cap_usd: float | None = None,
) -> UserBudgetResponse:
    user_cap = user_override_usd if user_override_usd is not None else LLM_BUDGET_PER_USER
    tenant_cap = tenant_cap_usd if tenant_cap_usd is not None else await get_tenant_monthly_cap()
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return UserBudgetResponse(
        user_id=user_id,
        user_cap_usd=user_cap,
        tenant_cap_usd=tenant_cap,
        period_resets_at=reset_iso,
    )


@router.get("", response_model=BudgetResponse)
async def get_budget(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> BudgetResponse:
    """Return the resolved tenant cap."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    return await _current_budget_payload()


@router.put("", response_model=BudgetResponse)
async def update_budget(
    request: BudgetUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> BudgetResponse:
    """Upsert the per-tenant budget override.

    ``tenant_cap_usd=None`` clears the override so the default
    applies again. Any finite positive value sets a hard cap. Zero and
    negative values are rejected — a zero cap effectively bricks the
    tenant's LLM traffic, and if an admin really wants that they can
    lower to the smallest sensible positive value instead.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    tenant_cap_usd = _validate_cap(request.tenant_cap_usd)
    await set_tenant_monthly_budget(
        tenant_cap_usd,
        updated_by=current_user.user_id,
    )
    return await _current_budget_payload()


@router.get("/users", response_model=UserBudgetListResponse)
async def list_user_budgets(
    user_id: list[str] | None = Query(None, description="Repeatable user id filter."),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> UserBudgetListResponse:
    """Return the resolved tenant and user caps for requested users."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    validated_user_ids = [_validate_user_id_for_request(value) for value in user_id] if user_id else None
    return await _list_user_budgets_payload(validated_user_ids)


@router.post("/users/query", response_model=UserBudgetListResponse)
async def query_user_budgets(
    request: UserBudgetQueryRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> UserBudgetListResponse:
    """Return per-user budget caps using a JSON body for large tenant user sets."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    validated_user_ids = (
        [_validate_user_id_for_request(value) for value in request.user_ids] if request.user_ids is not None else None
    )
    return await _list_user_budgets_payload(validated_user_ids, limit=request.limit)


async def _list_user_budgets_payload(
    validated_user_ids: list[str] | None,
    *,
    limit: int = 500,
) -> UserBudgetListResponse:
    values = await list_user_monthly_budgets(validated_user_ids, limit=limit)
    if not values:
        return UserBudgetListResponse(users=[])

    tenant_cap = await get_tenant_monthly_cap()
    users: list[UserBudgetResponse] = []
    for resolved_user_id, monthly_budget in values.items():
        users.append(
            await _user_budget_payload(
                resolved_user_id,
                monthly_budget,
                tenant_cap_usd=tenant_cap,
            )
        )
    return UserBudgetListResponse(users=users)


@router.put("/users", response_model=UserBudgetResponse)
async def update_user_budget(
    request: UserBudgetUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> UserBudgetResponse:
    """Upsert a user's monthly LLM budget override."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for budget settings.")
    user_id = _validate_user_id_for_request(request.user_id)
    user_cap_usd = _validate_cap(request.user_cap_usd)
    monthly_budget = await set_user_monthly_budget(
        user_id,
        user_cap_usd,
        updated_by=current_user.user_id,
    )
    return await _user_budget_payload(user_id, monthly_budget)
