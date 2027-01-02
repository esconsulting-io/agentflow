"""Brand profile API endpoints.

Exposes the singleton ``brand_profile`` row that drives the templated
``brand`` skill. Direct edits to ``/skills/brand`` are blocked (409); this
router is the only writer to the rendered brand-skill body.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Path, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, scope_or_tenant_admin
from agentflow_core.app.endpoints.principal_guards import BRANDING_WRITE_SCOPE
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.content_sources.first_party import BRAND_MODULE, first_party_enabled
from agentflow_core.error_codes import ErrorCode
from agentflow_core.first_party.brand import BrandUnavailableError, fonts, media
from agentflow_core.first_party.brand.brand_profile_service import (
    get_brand_profile,
    regenerate_brand_profile_from_website,
    reset_brand_profile,
    update_brand_profile,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.security.url_safety import UnsafeUrlError

logger = get_logger()

router = APIRouter(tags=["brand"])
_BRANDING_WRITE = scope_or_tenant_admin(BRANDING_WRITE_SCOPE)


# Strict 7-char ``#RRGGBB``. The frontend's BrandHexColorField normalises
# unprefixed hex to leading-``#`` on emit, so the wire format always has
# the hash; rejecting unprefixed input keeps direct API callers honest.
_HEX_PATTERN = r"^#[0-9A-Fa-f]{6}$"
DesignTokenPixel = Annotated[int, Field(ge=0, le=256)]
ColorUsageRule = Annotated[str, Field(min_length=1, max_length=240, pattern=r"\S")]
ShadowToken = Annotated[str, Field(min_length=1, max_length=240)]
TypographyWeight = Annotated[str, Field(min_length=1, max_length=20, pattern=r"\S")]


class StrictBrandModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _validate_http_url(value: str | None) -> str | None:
    if value is None:
        return None
    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must be absolute HTTP(S).")
    return value.strip()


class ColorRole(StrictBrandModel):
    role: Literal["key", "base", "accent"]
    name: str = Field(min_length=1, max_length=60)
    hex: str = Field(pattern=_HEX_PATTERN)
    description: str | None = Field(default=None, max_length=500)


class ColorBlendStop(StrictBrandModel):
    name: str = Field(min_length=1, max_length=60)
    hex: str = Field(pattern=_HEX_PATTERN)


class ColorBlend(StrictBrandModel):
    name: str = Field(min_length=1, max_length=60)
    stops: list[ColorBlendStop] = Field(min_length=2, max_length=6)


class TypographyStyle(StrictBrandModel):
    role: Literal["primary", "label"]
    family: str = Field(min_length=1, max_length=120)
    weights: list[TypographyWeight] = Field(min_length=1, max_length=12)
    casing: Literal["normal", "uppercase", "lowercase", "title"] | None = None


class HierarchyLevel(StrictBrandModel):
    level: Literal["h1", "h2", "h3", "body", "caption"]
    family: str = Field(min_length=1, max_length=120)
    weight: str = Field(min_length=1, max_length=20)
    size_px: int | None = Field(default=None, ge=1, le=400)
    casing: Literal["normal", "uppercase", "lowercase"] | None = None


class BrandLink(StrictBrandModel):
    label: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        validated = _validate_http_url(value)
        if validated is None:
            raise ValueError("URL is required.")
        return validated


class DesignTokens(StrictBrandModel):
    website_images: list[BrandLink] = Field(default_factory=list, max_length=16)
    radius_px: list[DesignTokenPixel] = Field(default_factory=list, max_length=8)
    spacing_px: list[DesignTokenPixel] = Field(default_factory=list, max_length=12)
    website_samples: list[Annotated[str, Field(min_length=1, max_length=600)]] = Field(
        default_factory=list, max_length=16
    )
    shadow_tokens: list[ShadowToken] = Field(default_factory=list, max_length=8)


class BrandProfileBase(StrictBrandModel):
    """Editable BrandProfile fields. All optional; partial updates honour omitted keys."""

    company_name: str | None = Field(default=None, max_length=255)
    overview: str | None = Field(default=None, max_length=8000)
    colors: list[ColorRole] | None = Field(default=None, max_length=16)
    color_blends: list[ColorBlend] | None = Field(default=None, max_length=4)
    color_usage_rules: list[ColorUsageRule] | None = Field(default=None, max_length=8)
    typography: list[TypographyStyle] | None = Field(default=None, max_length=4)
    hierarchy: list[HierarchyLevel] | None = Field(default=None, max_length=8)
    social_links: list[BrandLink] | None = Field(default=None, max_length=12)
    company_links: list[BrandLink] | None = Field(default=None, max_length=16)
    hero_image_url: str | None = Field(default=None, max_length=2048)
    design_tokens: DesignTokens | None = None

    @field_validator("hero_image_url")
    @classmethod
    def validate_hero_image_url(cls, value: str | None) -> str | None:
        return _validate_http_url(value)


class BrandProfileResponse(BrandProfileBase):
    autofill_available: bool = Field(description="Whether this installation enables managed Brand autofill.")
    updated_by_user_id: str | None
    updated_at: datetime | None


def _profile_response(profile: dict) -> dict:
    return {**profile, "autofill_available": first_party_enabled(BRAND_MODULE)}


@router.get(
    "/brand-profile",
    response_model=None,
    responses={200: {"model": BrandProfileResponse}},
    summary="Get brand profile",
    dependencies=[Depends(get_current_user)],
)
async def get_brand_profile_endpoint() -> dict:
    # FastAPI's default jsonable_encoder serializes ``updated_at: datetime``
    # to ISO 8601, so the dict can be returned as-is.
    return _profile_response(await get_brand_profile())


@router.put(
    "/brand-profile",
    response_model=None,
    responses={200: {"model": BrandProfileResponse}},
    summary="Update brand profile",
    description=f"Requires `{BRANDING_WRITE_SCOPE}` or tenant-admin authority.",
)
async def put_brand_profile_endpoint(
    request: BrandProfileBase,
    current_user: AuthenticatedPrincipal = authorize(
        _BRANDING_WRITE,
        detail="Tenant admin permission required for brand profile changes.",
        principal=Depends(get_current_principal),
    ),
) -> dict:
    # ``model_dump`` collapses nested profile models into dicts for SQL bind vars.
    fields = request.model_dump(exclude_unset=True)
    return _profile_response(await update_brand_profile(fields, updated_by=current_user.user_id))


@router.post(
    "/brand-profile/regenerate",
    response_model=None,
    responses={200: {"model": BrandProfileResponse}, **api_error_responses(503)},
    summary="Regenerate the brand profile from the tenant's website",
    description=f"Requires `{BRANDING_WRITE_SCOPE}` or tenant-admin authority.",
)
async def regenerate_brand_profile_endpoint(
    current_user: AuthenticatedPrincipal = authorize(
        _BRANDING_WRITE,
        detail="Tenant admin permission required for brand regenerate.",
        principal=Depends(get_current_principal),
    ),
) -> dict:
    """Re-scrape ``tenant_config.website_url`` and overwrite the saved profile.

    Synchronous: blocks on the LLM call so the UI can refresh on the response.
    Returns the updated profile. ``409`` when no website URL is set, ``400``
    if the URL fails SSRF validation, ``502`` on fetch failure.
    """
    try:
        return _profile_response(await regenerate_brand_profile_from_website(updated_by=current_user.user_id))
    except BrandUnavailableError:
        raise ApiError(
            503, ErrorCode.BRAND_UNAVAILABLE, "Website autofill is unavailable in this installation."
        ) from None
    except UnsafeUrlError as exc:
        raise ApiError(400, ErrorCode.BRAND_GENERATION_INVALID, str(exc)) from None
    except LookupError as exc:
        raise ApiError(409, ErrorCode.BRAND_GENERATION_CONFLICT, str(exc)) from None
    except Exception as exc:  # noqa: BLE001 — surface upstream HTTP / parser failures as 502
        logger.warning(
            "Brand regenerate failed",
            event="brand_profile.regenerate.failed",
            data=exception_log_data(exc),
        )
        raise ApiError(502, ErrorCode.BRAND_GENERATION_FAILED, "Could not regenerate brand profile.") from None


@router.post(
    "/brand-profile/reset",
    response_model=None,
    responses={200: {"model": BrandProfileResponse}},
    summary="Reset brand profile to defaults",
    description=f"Requires `{BRANDING_WRITE_SCOPE}` or tenant-admin authority.",
)
async def reset_brand_profile_endpoint(
    current_user: AuthenticatedPrincipal = authorize(
        _BRANDING_WRITE,
        detail="Tenant admin permission required for brand reset.",
        principal=Depends(get_current_principal),
    ),
) -> dict:
    return _profile_response(await reset_brand_profile(updated_by=current_user.user_id))


BrandWriter = Annotated[
    AuthenticatedPrincipal,
    authorize(
        _BRANDING_WRITE,
        detail="Tenant admin permission required for brand image changes.",
        principal=Depends(get_current_principal),
    ),
]


@router.get("/brand-fonts", summary="Load the tenant’s presentation fonts")
async def presentation_fonts(
    family: Annotated[list[Annotated[str, Field(min_length=1, max_length=120)]], Query(min_length=1, max_length=8)],
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    limit: Annotated[int, Query(ge=1, le=8)] = 8,
) -> list[fonts.Face]:
    """Return matching presentation font faces for this tenant, including embedded font data."""
    return await fonts.faces(current_user.tenant_name, family, limit=limit)


@router.get("/brand-media")
async def list_brand_media(
    current_user: AuthenticatedPrincipal = Depends(get_current_user), limit: Annotated[int, Query(ge=1, le=1000)] = 1000
) -> list[str]:
    """List stored brand asset names for the authenticated tenant."""
    return await media.list_uploads(current_user.tenant_name, limit=limit)


@router.post("/brand-media/{kind}", status_code=201)
async def upload_brand_media(kind: media.MediaKind, file: UploadFile, current_user: BrandWriter) -> str:
    """Save an image, font or presentation in the tenant brand library."""
    try:
        return await media.save_upload(
            current_user.tenant_name,
            kind,
            file.filename or "image",
            await file.read(
                (media.MAX_REFERENCE_BYTES if kind in ("presentations", "templates") else media.MAX_BYTES) + 1
            ),
        )
    except ValueError as exc:
        raise ApiError(
            422,
            ErrorCode.VALIDATION_ERROR,
            "Use a self-contained PPTX up to 16 MB with 1–60 visible slides."
            if kind in ("presentations", "templates")
            else fonts.FONT_ERROR
            if kind == "fonts"
            else media.IMAGE_ERROR,
        ) from exc


@router.delete("/brand-media/{kind}/{name}", status_code=204)
async def delete_brand_media(
    kind: media.MediaKind, name: Annotated[str, Path(pattern=media.MEDIA_NAME)], current_user: BrandWriter
) -> None:
    """Remove the named asset from the tenant brand library."""
    await media.remove_upload(current_user.tenant_name, kind, name)
