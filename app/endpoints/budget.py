"""Admin endpoints for the per-tenant LLM budget cap.

``GET /api/v1/admin/budget`` returns the DB-stored override (``None`` means
"inherit env default"), the effective cap that's actually enforced, and the
next reset timestamp.

``PUT /api/v1/admin/budget`` upserts the override. ``monthly_budget_usd=null``
clears the override; a positive value sets a hard cap. The cache is busted
on write so the new value is live on the next LLM call, not after the 60s
TTL.

Both routes are gated by ``get_current_user`` **and** ``require_user_principal``:
machine tokens shouldn't be able to raise their own tenant's cap by calling
an internal job API.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import require_user_principal
from framework.llm.litellm_service import next_month_reset_utc
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.tenant_config_service import (
    get_effective_monthly_budget,
    get_tenant_monthly_budget,
    set_tenant_monthly_budget,
)

logger = get_logger()

router = APIRouter(prefix="/admin/budget", tags=["admin-budget"])


class BudgetResponse(BaseModel):
    """Admin budget payload.

    ``monthly_budget_usd`` is the DB value (``None`` = inherit env
    fallback); ``effective_monthly_budget_usd`` is what ``check_tenant_budget``
    actually enforces. The two only differ when the override is unset.
    """

    monthly_budget_usd: float | None = Field(
        ..., description="Per-tenant override; null means the env fallback is in effect."
    )
    effective_monthly_budget_usd: float = Field(
        ..., description="The cap actually enforced on LLM calls (override or env fallback)."
    )
    period_resets_at: str = Field(..., description="ISO-8601 UTC timestamp when the monthly window rolls over.")


class BudgetUpdateRequest(BaseModel):
    """Update payload — ``None`` clears the override.

    Positive values override the env default. Zero and negative values are
    rejected at the endpoint layer so the UI can surface a validation
    message instead of silently disabling budget enforcement.
    """

    monthly_budget_usd: float | None


async def _current_budget_payload() -> BudgetResponse:
    override = await get_tenant_monthly_budget()
    effective = await get_effective_monthly_budget()
    reset_iso = next_month_reset_utc().isoformat().replace("+00:00", "Z")
    return BudgetResponse(
        monthly_budget_usd=override,
        effective_monthly_budget_usd=effective,
        period_resets_at=reset_iso,
    )


@router.get("", response_model=BudgetResponse)
async def get_budget(
    current_user: Auth0User = Depends(get_current_user),
) -> BudgetResponse:
    """Return the current per-tenant budget override + effective cap."""
    require_user_principal(current_user, detail="Admin budget is user-scoped.")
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
    require_user_principal(current_user, detail="Admin budget is user-scoped.")
    if request.monthly_budget_usd is not None and request.monthly_budget_usd <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="monthly_budget_usd must be greater than 0 when provided (use null to clear).",
        )
    await set_tenant_monthly_budget(
        request.monthly_budget_usd,
        updated_by=current_user.auth0_user_id,
    )
    return await _current_budget_payload()
