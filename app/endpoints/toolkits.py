"""Customer toolkit import endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import get_agent_registry
from app.endpoints.tool_permissions import require_tool_scope_for_machine
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.registry import tool_registry
from framework.services.customer_toolkit_service import (
    CustomerToolkitError,
    export_customer_toolkit,
    import_customer_toolkit,
    list_customer_toolkits,
    preview_customer_toolkit_source,
    uninstall_customer_toolkit,
)
from framework.tools.sandbox.probe import customer_toolkits_enabled

router = APIRouter(
    prefix="/toolkits",
    tags=["toolkits"],
)


class ToolkitValidateRequest(BaseModel):
    """Request body for validating a tenant JavaScript toolkit module."""

    model_config = ConfigDict(extra="forbid")

    source: str
    module_name: str
    filename: str = "module.ts"

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_manifest(cls, data: Any) -> Any:
        if isinstance(data, dict) and "manifest" in data:
            raise ValueError(
                "manifest-based toolkit requests were replaced with source, module_name, and optional filename. "
                "Post the JavaScript module source instead of a JSON manifest."
            )
        return data


class ToolkitImportRequest(ToolkitValidateRequest):
    """Request body for importing a tenant JavaScript toolkit module."""

    target_agent_ids: list[str] | None = None

    @field_validator("target_agent_ids")
    @classmethod
    def validate_target_agent_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("target_agent_ids cannot be empty when provided")
        cleaned = []
        seen = set()
        for raw in value:
            if not isinstance(raw, str) or not raw or raw != raw.strip():
                raise ValueError("target_agent_ids entries must be non-empty strings")
            if raw not in seen:
                cleaned.append(raw)
                seen.add(raw)
        return cleaned


class ToolkitToolPreviewResponse(BaseModel):
    export_name: str
    name: str
    description: str
    args_schema: dict[str, Any]
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    tags: list[str]


class ToolkitValidateResponse(BaseModel):
    valid: Literal[True]
    module_name: str
    sha256: str
    tools: list[ToolkitToolPreviewResponse]


class ImportedToolkitToolResponse(BaseModel):
    name: str
    tool_id: str
    status: Literal["created", "updated"]
    assigned_agent_ids: list[str]
    revision: int
    export_name: str


class ToolkitImportResponse(BaseModel):
    module_name: str
    sha256: str
    s3_key: str
    tools: list[ImportedToolkitToolResponse]


class ListedToolkitToolResponse(BaseModel):
    name: str
    id: str
    export_name: str | None = None
    revision: int | None = None


class ListedToolkitResponse(BaseModel):
    module_name: str
    sha256: str | None = None
    s3_key: str | None = None
    tools: list[ListedToolkitToolResponse]


class ToolkitExportResponse(BaseModel):
    module_name: str
    sha256: str | None = None
    source: str
    tools: list[ToolkitToolPreviewResponse]


class ToolkitUninstallResponse(BaseModel):
    module_name: str
    removed_tools: list[str]


async def _require_toolkit_admin(current_user: AuthenticatedPrincipal) -> None:
    if not customer_toolkits_enabled():
        raise HTTPException(status_code=403, detail="Customer toolkits are disabled for this deployment.")
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for customer toolkit changes.",
    )
    require_tool_scope_for_machine(current_user, "tools:write")


@router.post("/validate", response_model=ToolkitValidateResponse)
async def validate_toolkit(
    request: ToolkitValidateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Validate a customer toolkit JavaScript module without importing tools."""
    await _require_toolkit_admin(current_user)
    try:
        preview = preview_customer_toolkit_source(
            request.source,
            module_name=request.module_name,
            filename=request.filename,
        )
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return preview


@router.post("/import", response_model=ToolkitImportResponse)
async def import_toolkit(
    request: ToolkitImportRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Import a customer toolkit JavaScript module into the current tenant."""
    await _require_toolkit_admin(current_user)
    try:
        result = await import_customer_toolkit(
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
            source=request.source,
            module_name=request.module_name,
            filename=request.filename,
            target_agent_ids=request.target_agent_ids,
        )
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    tool_registry.invalidate_tenant_state()
    registry = get_agent_registry()
    await registry.invalidate_cache()

    return asdict(result)


@router.get("", response_model=list[ListedToolkitResponse])
async def list_toolkits(current_user: AuthenticatedPrincipal = Depends(get_current_user)):
    """List customer toolkit modules imported into the current tenant."""
    await _require_toolkit_admin(current_user)
    return await list_customer_toolkits()


@router.get("/{module_name}/export", response_model=ToolkitExportResponse)
async def export_toolkit(
    module_name: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ToolkitExportResponse:
    """Export an installed customer toolkit module."""
    await _require_toolkit_admin(current_user)
    try:
        payload = await export_customer_toolkit(module_name)
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ToolkitExportResponse(**payload)


@router.delete("/{module_name}", response_model=ToolkitUninstallResponse)
async def uninstall_toolkit(
    module_name: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ToolkitUninstallResponse:
    """Remove all tools imported from a customer toolkit module."""
    await _require_toolkit_admin(current_user)
    try:
        result = await uninstall_customer_toolkit(module_name)
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    tool_registry.invalidate_tenant_state()
    registry = get_agent_registry()
    await registry.invalidate_cache()
    return ToolkitUninstallResponse(module_name=result.module_name, removed_tools=result.removed_tools)
