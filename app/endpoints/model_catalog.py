"""Read-only status for the code-owned model catalog."""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.llm.model_catalog import get_model_catalog_service
from framework.llm.model_registry import get_code_catalog_digest, is_model_catalog_ready

router = APIRouter(prefix="/llm/catalog", tags=["llm"])

_ADMIN_DETAIL = "This endpoint requires a tenant admin principal."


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
    status = get_model_catalog_service().status()
    status.update(
        auto_refresh_enabled=False,
        rollback_available=False,
        litellm_projection_enabled=False,
        catalog_ready=is_model_catalog_ready(),
        source_versions={"code_model_catalog": get_code_catalog_digest()},
    )
    return CatalogStatusResponse(**status)


@router.get("", response_model=CatalogStatusResponse)
async def get_model_catalog_status(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
    """Code catalog readiness; legacy status fields remain for existing readers."""
    await require_tenant_admin_principal(current_user, detail=_ADMIN_DETAIL)
    return _status_response()
