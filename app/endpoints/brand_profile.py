"""Brand profile API endpoints.

Exposes the singleton ``brand_profile`` row that drives the templated
``brand`` skill. Direct edits to ``/skills/brand`` are blocked (409); this
router is the only writer to the rendered brand-skill body.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.logging.enhanced_logger import get_logger
from framework.services.brand_profile_service import (
    get_brand_profile,
    regenerate_brand_profile_from_website,
    reset_brand_profile,
    update_brand_profile,
)

logger = get_logger()

router = APIRouter(tags=["brand"])


class ColorToken(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    # Strict 7-char ``#RRGGBB``. The frontend's BrandHexColorField normalises
    # unprefixed hex to leading-``#`` on emit, so the wire format always has
    # the hash; rejecting unprefixed input keeps direct API callers honest.
    hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class BrandProfileBase(BaseModel):
    """Editable BrandProfile fields. All optional; partial updates honour omitted keys."""

    company_name: str | None = Field(default=None, max_length=255)
    overview: str | None = Field(default=None, max_length=8000)
    primary_colors: list[ColorToken] | None = Field(default=None, max_length=8)
    accent_colors: list[ColorToken] | None = Field(default=None, max_length=8)


@router.get("/brand-profile", summary="Get brand profile", dependencies=[Depends(get_current_user)])
async def get_brand_profile_endpoint() -> dict:
    # FastAPI's default jsonable_encoder serializes ``updated_at: datetime``
    # to ISO 8601, so the dict can be returned as-is.
    return await get_brand_profile()


@router.put("/brand-profile", summary="Update brand profile")
async def put_brand_profile_endpoint(
    request: BrandProfileBase,
    current_user: Auth0User = Depends(get_current_user),
) -> dict:
    await require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand profile changes.")
    # ``model_dump`` collapses nested ColorToken instances into dicts for SQL bind vars.
    fields = request.model_dump(exclude_unset=True)
    return await update_brand_profile(fields, updated_by=current_user.auth0_user_id)


@router.post(
    "/brand-profile/regenerate",
    summary="Regenerate the brand profile from the tenant's website",
)
async def regenerate_brand_profile_endpoint(
    current_user: Auth0User = Depends(get_current_user),
) -> dict:
    """Re-scrape ``tenant_config.website_url`` and overwrite the saved profile.

    Synchronous: blocks on the LLM call so the UI can refresh on the response.
    Returns the updated profile. ``409`` when no website URL is set, ``400``
    if the URL fails SSRF validation, ``502`` on fetch failure.
    """
    await require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand regenerate.")
    try:
        return await regenerate_brand_profile_from_website(updated_by=current_user.auth0_user_id)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001 — surface upstream HTTP / parser failures as 502
        logger.warning(
            f"Brand regenerate failed: {exc}",
            event="brand_profile.regenerate.failed",
            data={"error": str(exc)},
        )
        raise HTTPException(status_code=502, detail="Could not regenerate brand profile.") from None


@router.post("/brand-profile/reset", summary="Reset brand profile to defaults")
async def reset_brand_profile_endpoint(current_user: Auth0User = Depends(get_current_user)) -> dict:
    await require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand reset.")
    return await reset_brand_profile(updated_by=current_user.auth0_user_id)
