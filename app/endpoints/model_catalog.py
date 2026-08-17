"""Admin endpoints for the refreshable model-catalog overlay.

Mounted under ``/api/v1/llm/catalog``. Same tenant-admin guard as the other
``/llm/config/*`` admin routes.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.llm.model_catalog import (
    ModelCatalogDisabledError,
    ModelCatalogRefreshError,
    get_model_catalog_service,
)

router = APIRouter(prefix="/llm/catalog", tags=["llm"])

_ADMIN_DETAIL = "This endpoint requires a tenant admin principal."


class CatalogDriftEntry(BaseModel):
    """One overlay field where the effective spec differs from the code registry."""

    model: str
    field: str
    code_value: Any
    effective_value: Any
    provenance: str


class CatalogFinding(BaseModel):
    """A per-model validation outcome (warning or rejection) from the active snapshot."""

    model: str
    field: str
    kind: str
    code_value: Any | None = None
    applied_value: Any | None = None
    source: str | None = None
    reason: str | None = None


class CatalogStatusResponse(BaseModel):
    auto_refresh_enabled: bool
    snapshot_active: bool
    snapshot_id: str | None
    fetched_at: str | None
    snapshot_age_seconds: float | None
    snapshot_stale: bool
    refresh_interval_seconds: int
    applied_count: int
    discovered_count: int
    persisted_snapshot_loaded: bool
    persisted_snapshot_path: str
    persisted_snapshot_last_error: str | None
    rollback_available: bool
    warnings: list[CatalogFinding]
    rejected: list[CatalogFinding]
    drift: list[CatalogDriftEntry]


def _status_response() -> CatalogStatusResponse:
    return CatalogStatusResponse(**get_model_catalog_service().status())


@router.get("", response_model=CatalogStatusResponse)
async def get_model_catalog_status(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Active snapshot status plus per-field drift of effective specs vs the code registry."""
    await require_tenant_admin_principal(current_user, detail=_ADMIN_DETAIL)
    return _status_response()


@router.post("/refresh", response_model=CatalogStatusResponse)
async def refresh_model_catalog(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Force a catalog refresh now and return the resulting status."""
    await require_tenant_admin_principal(current_user, detail=_ADMIN_DETAIL)
    service = get_model_catalog_service()
    try:
        await service.refresh()
    except ModelCatalogDisabledError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ModelCatalogRefreshError as e:
        raise HTTPException(
            status_code=502,
            detail={
                "error": f"Model catalog refresh failed: {e}",
                "active_snapshot_id": service.active_snapshot_id,
            },
        ) from e
    return _status_response()


@router.post("/rollback", response_model=CatalogStatusResponse)
async def rollback_model_catalog(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Swap back to the previous catalog snapshot and return the resulting status."""
    await require_tenant_admin_principal(current_user, detail=_ADMIN_DETAIL)
    if not get_model_catalog_service().rollback():
        raise HTTPException(status_code=409, detail="No previous catalog snapshot to roll back to")
    return _status_response()
