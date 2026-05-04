"""Brand profile API endpoints.

Exposes the singleton ``brand_profile`` row that drives the templated
``brand`` skill. Direct edits to ``/skills/brand`` are blocked (409); this
router is the only writer to the rendered brand-skill body.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError, normalize_user_url
from framework.logging.enhanced_logger import get_logger
from framework.services.brand_profile_service import (
    get_brand_profile,
    reset_brand_profile,
    update_brand_profile,
)
from framework.services.website_to_brand import (
    BrandAssetSuggestion,
    BrandSuggestion,
    suggest_brand_profile_from_url,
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
    tagline: str | None = Field(default=None, max_length=500)
    mission: str | None = Field(default=None, max_length=2000)
    industry: str | None = Field(default=None, max_length=120)
    boilerplate: str | None = Field(default=None, max_length=4000)
    voice_descriptors: list[str] | None = Field(default=None, max_length=12)
    style_guide_base: str | None = Field(default=None, max_length=20)
    use_contractions: bool | None = None
    use_oxford_comma: bool | None = None
    pronoun_default: str | None = Field(default=None, max_length=40)
    pronoun_custom: str | None = Field(default=None, max_length=120)
    heading_case: str | None = Field(default=None, max_length=20)
    critical_donts: list[str] | None = Field(default=None, max_length=30)
    primary_colors: list[ColorToken] | None = Field(default=None, max_length=8)
    accent_colors: list[ColorToken] | None = Field(default=None, max_length=8)
    heading_font: str | None = Field(default=None, max_length=120)
    label_font: str | None = Field(default=None, max_length=120)
    photography_style: str | None = Field(default=None, max_length=40)


class AutoFillRequest(BaseModel):
    url: str = Field(min_length=1)

    @field_validator("url", mode="before")
    @classmethod
    def _coerce_url(cls, value: object) -> object:
        # Accept bare hostnames (``syncly.us``) by auto-prefixing ``https://``
        # before downstream SSRF / scheme validation runs in
        # ``assert_url_fetch_allowed``. Pydantic's ``min_length=1`` runs after
        # this coercion, so a normalized ``None`` (blank input) still fails
        # validation cleanly rather than reaching the endpoint as an empty
        # string.
        if not isinstance(value, str):
            return value
        return normalize_user_url(value)


class AutoFillResponse(BaseModel):
    profile: BrandSuggestion
    assets: BrandAssetSuggestion
    source_url: str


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
    require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand profile changes.")
    # ``model_dump`` collapses nested ColorToken instances into dicts for SQL bind vars.
    fields = request.model_dump(exclude_unset=True)
    return await update_brand_profile(fields, updated_by=current_user.auth0_user_id)


@router.post(
    "/brand-profile/auto-fill",
    summary="Suggest a brand profile from a website URL",
    response_model=AutoFillResponse,
)
async def auto_fill_brand_profile(
    request: AutoFillRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> AutoFillResponse:
    require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand auto-fill.")

    try:
        suggestion = await suggest_brand_profile_from_url(str(request.url))
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001 — surface upstream HTTP / parser failures as 502
        logger.warning(
            f"Brand auto-fill fetch failed for {request.url}: {exc}",
            event="brand_profile.auto_fill.failed",
            data={"url": str(request.url), "error": str(exc)},
        )
        raise HTTPException(status_code=502, detail="Could not fetch the supplied URL.") from None

    return AutoFillResponse(
        profile=suggestion.profile,
        assets=suggestion.assets,
        source_url=suggestion.source_url,
    )


@router.post("/brand-profile/reset", summary="Reset brand profile to defaults")
async def reset_brand_profile_endpoint(current_user: Auth0User = Depends(get_current_user)) -> dict:
    require_tenant_admin_principal(current_user, detail="Tenant admin scope required for brand reset.")
    return await reset_brand_profile(updated_by=current_user.auth0_user_id)
