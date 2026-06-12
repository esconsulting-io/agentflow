"""Customer toolkit import endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import get_agent_registry
from app.endpoints.tool_permissions import require_tool_scope_for_machine
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.registry import tool_registry
from framework.services.customer_toolkit_service import (
    CustomerToolkitError,
    export_customer_toolkit,
    import_customer_toolkit,
    list_customer_toolkits,
    preview_customer_toolkit_manifest,
    uninstall_customer_toolkit,
)
from framework.tools.secure_executor import customer_toolkits_enabled

router = APIRouter(
    prefix="/toolkits",
    tags=["toolkits"],
)


class ToolkitValidateRequest(BaseModel):
    """Request body for validating a customer toolkit manifest."""

    model_config = ConfigDict(extra="forbid")

    manifest: dict[str, Any]


class ToolkitImportRequest(ToolkitValidateRequest):
    """Request body for importing a customer toolkit manifest."""

    target_agent_ids: list[str] | None = None
    credentials_by_tool: Any | None = Field(default=None, repr=False)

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
    name: str
    description: str
    credential_requirements: list[str]
    requires_approval: bool


class ToolkitValidateResponse(BaseModel):
    valid: Literal[True]
    toolkit_id: str
    name: str | None = None
    version: str
    description: str | None = None
    tools: list[ToolkitToolPreviewResponse]


class ImportedToolkitToolResponse(BaseModel):
    name: str
    tool_id: str
    status: Literal["created", "updated"]
    assigned_agent_ids: list[str]
    revision: int


class ToolkitImportResponse(BaseModel):
    toolkit_id: str
    toolkit_name: str | None = None
    toolkit_version: str
    sha256: str
    s3_key: str
    tools: list[ImportedToolkitToolResponse]


class ListedToolkitToolResponse(BaseModel):
    name: str
    id: str
    revision: int | None = None


class ListedToolkitResponse(BaseModel):
    toolkit_id: str
    name: str | None = None
    version: str
    sha256: str | None = None
    s3_key: str | None = None
    tools: list[ListedToolkitToolResponse]


class ToolkitExportResponse(BaseModel):
    manifest: dict[str, Any]


class ToolkitUninstallResponse(BaseModel):
    toolkit_id: str
    removed_tools: list[str]


async def _require_toolkit_admin(current_user: Auth0User) -> None:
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
    current_user: Auth0User = Depends(get_current_user),
):
    """Validate a customer toolkit manifest without importing tools."""
    await _require_toolkit_admin(current_user)
    try:
        preview = preview_customer_toolkit_manifest(request.manifest)
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"valid": True, **preview}


@router.post("/import", response_model=ToolkitImportResponse)
async def import_toolkit(
    request: ToolkitImportRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Import a customer toolkit into the current tenant."""
    await _require_toolkit_admin(current_user)
    try:
        result = await import_customer_toolkit(
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
            manifest_payload=request.manifest,
            target_agent_ids=request.target_agent_ids,
            credentials_by_tool=request.credentials_by_tool,
        )
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    tool_registry.invalidate_tenant_state()
    registry = get_agent_registry()
    await registry.invalidate_cache()

    return asdict(result)


@router.get("", response_model=list[ListedToolkitResponse])
async def list_toolkits(current_user: Auth0User = Depends(get_current_user)):
    """List customer toolkits imported into the current tenant."""
    await _require_toolkit_admin(current_user)
    return await list_customer_toolkits()


@router.get("/{toolkit_id}/export", response_model=ToolkitExportResponse)
async def export_toolkit(
    toolkit_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> ToolkitExportResponse:
    """Export an installed customer toolkit as a manifest."""
    await _require_toolkit_admin(current_user)
    try:
        manifest = await export_customer_toolkit(toolkit_id)
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ToolkitExportResponse(manifest=manifest)


@router.delete("/{toolkit_id}", response_model=ToolkitUninstallResponse)
async def uninstall_toolkit(
    toolkit_id: str,
    current_user: Auth0User = Depends(get_current_user),
) -> ToolkitUninstallResponse:
    """Remove all tools imported by a customer toolkit."""
    await _require_toolkit_admin(current_user)
    try:
        result = await uninstall_customer_toolkit(toolkit_id)
    except CustomerToolkitError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    tool_registry.invalidate_tenant_state()
    registry = get_agent_registry()
    await registry.invalidate_cache()
    return ToolkitUninstallResponse(toolkit_id=result.toolkit_id, removed_tools=result.removed_tools)
