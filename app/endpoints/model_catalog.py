"""Status and installation-operator controls for the shared model catalog."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from app.endpoints.principal_guards import require_model_catalog_manager_principal, require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.llm.model_catalog import (
    ModelCatalogDisabledError,
    ModelCatalogRefreshError,
    get_model_catalog_service,
)
from framework.security.redaction import redact_text

router = APIRouter(prefix="/llm/catalog", tags=["llm"])

_ADMIN_DETAIL = "This endpoint requires a tenant admin principal."
_MANAGE_DETAIL = "This endpoint requires the agentflow:model-catalog:manage scope."


class CatalogDriftEntry(BaseModel):
    """One overlay field where the effective spec differs from the code registry."""

    model_config = ConfigDict(extra="forbid")

    model: str
    field: str
    code_value: Any
    effective_value: Any
    provenance: str


class CatalogFinding(BaseModel):
    """A per-model validation outcome (warning or rejection) from the active snapshot."""

    model_config = ConfigDict(extra="forbid")

    model: str
    field: str
    kind: str
    code_value: Any | None = None
    applied_value: Any | None = None
    source: str | None = None
    reason: str | None = None


class CatalogProjectionMetadata(BaseModel):
    """Catalog identity and provenance projected into LiteLLM."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    fetched_at: str
    provenance: dict[str, str]
    source_versions: dict[str, str]


class CatalogProjectionStatus(BaseModel):
    """Observable result of installing the active rate card into LiteLLM."""

    model_config = ConfigDict(extra="forbid")

    metadata: CatalogProjectionMetadata
    added_keys: list[str]
    replaced_keys: list[str]
    unchanged_keys: list[str]
    removed_keys: list[str]
    conflicted_keys: list[str]
    managed_keys: list[str]


class CatalogStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_refresh_enabled: bool
    snapshot_active: bool
    snapshot_id: str | None
    source_versions: dict[str, str]
    fetched_at: str | None
    snapshot_age_seconds: float | None
    snapshot_stale: bool
    catalog_ready: bool
    database_revision: int
    last_refresh_error: str | None
    last_refresh_succeeded_at: str | None
    refresh_interval_seconds: int
    applied_count: int
    discovered_count: int
    persisted_snapshot_loaded: bool
    persisted_snapshot_path: str
    persisted_snapshot_last_error: str | None
    persisted_snapshot_readable_schema_versions: list[int]
    persisted_snapshot_write_schema_version: int
    catalog_degraded_reason: str | None
    litellm_projection_enabled: bool
    litellm_projection: CatalogProjectionStatus | None
    litellm_projection_error: str | None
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
    """Force a globally serialized catalog refresh and return the resulting status."""
    await require_model_catalog_manager_principal(current_user, detail=_MANAGE_DETAIL)
    service = get_model_catalog_service()
    try:
        await service.refresh()
    except ModelCatalogDisabledError as exc:
        raise HTTPException(status_code=409, detail=redact_text(str(exc))) from exc
    except ModelCatalogRefreshError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "error": redact_text(f"Model catalog refresh failed: {exc}"),
                "active_snapshot_id": service.active_snapshot_id,
            },
        ) from exc
    return _status_response()


@router.post("/rollback", response_model=CatalogStatusResponse)
async def rollback_model_catalog(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Durably swap the shared catalog head to the previous snapshot."""
    await require_model_catalog_manager_principal(current_user, detail=_MANAGE_DETAIL)
    service = get_model_catalog_service()
    try:
        rolled_back = await service.rollback_with_persistence()
    except ModelCatalogRefreshError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "error": redact_text(f"Model catalog rollback failed: {exc}"),
                "active_snapshot_id": service.active_snapshot_id,
            },
        ) from exc
    if not rolled_back:
        raise HTTPException(status_code=409, detail="No previous catalog snapshot to roll back to")
    return _status_response()
