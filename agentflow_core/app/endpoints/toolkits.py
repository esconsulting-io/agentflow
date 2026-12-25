"""Customer toolkit import endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, resource_writer
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.endpoints.shared import invalidate_tenant_runtime_caches
from agentflow_core.app.endpoints.tool_permissions import require_tool_scope_for_machine
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.tools.customer_toolkit_service import (
    CustomerToolkitError,
    export_customer_toolkit,
    import_customer_toolkit,
    list_customer_toolkits,
    preview_customer_toolkit_source,
    uninstall_customer_toolkit,
)
from agentflow_core.tools.sandbox.probe import customer_toolkits_enabled

router = APIRouter(
    prefix="/toolkits",
    tags=["toolkits"],
)


class ToolkitValidateRequest(BaseModel):
    """Request body for validating or importing a tenant JavaScript toolkit module."""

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
    """Request body for importing a module and assigning its tools to an agent."""

    agent_id: str
    assign_to_agent: StrictBool = True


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


_TOOLKIT_ADMIN_MESSAGE = "Tenant admin permission required for customer toolkit changes."
# Route gate for toolkit writes: an agent-resource admin; a machine token also needs tools:write.
_TOOLKIT_WRITE_GATE = authorize(resource_writer("tools:write", "tools:admin", "tools:*"), detail=_TOOLKIT_ADMIN_MESSAGE)


def _require_customer_toolkits_enabled() -> None:
    if not customer_toolkits_enabled():
        raise ApiError(403, ErrorCode.TOOLKITS_DISABLED, "Customer toolkits are disabled for this deployment.")


async def _require_toolkit_admin(current_user: AuthenticatedPrincipal) -> None:
    _require_customer_toolkits_enabled()
    await require_tenant_admin_principal(
        current_user,
        detail=_TOOLKIT_ADMIN_MESSAGE,
    )
    require_tool_scope_for_machine(current_user, "tools:write")


@router.post("/validate", response_model=ToolkitValidateResponse, dependencies=[_TOOLKIT_WRITE_GATE])
async def validate_toolkit(
    request: ToolkitValidateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Validate a customer toolkit JavaScript module without importing tools."""
    _require_customer_toolkits_enabled()
    try:
        preview = preview_customer_toolkit_source(
            request.source,
            module_name=request.module_name,
            filename=request.filename,
        )
    except CustomerToolkitError as exc:
        raise ApiError(422, ErrorCode.TOOLKIT_VALIDATION_FAILED, str(exc)) from exc
    return preview


@router.post("/import", response_model=ToolkitImportResponse, dependencies=[_TOOLKIT_WRITE_GATE])
async def import_toolkit(
    request: ToolkitImportRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Import a customer toolkit JavaScript module into the current tenant."""
    _require_customer_toolkits_enabled()
    try:
        result = await import_customer_toolkit(
            principal=current_user,
            agent_id=request.agent_id,
            assign_to_agent=request.assign_to_agent,
            source=request.source,
            module_name=request.module_name,
            filename=request.filename,
        )
    except CustomerToolkitError as exc:
        raise ApiError(422, ErrorCode.TOOLKIT_IMPORT_INVALID, str(exc)) from exc

    await invalidate_tenant_runtime_caches(tools=True, operation="toolkit import")

    return asdict(result)


# Imported toolkit modules are a tenant configuration catalog; the cap bounds the response.
TOOLKIT_LIST_LIMIT = 100


@router.get("", response_model=list[ListedToolkitResponse])
async def list_toolkits(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    limit: Annotated[
        int, Query(ge=1, le=TOOLKIT_LIST_LIMIT, description="Most toolkit modules to return, by module name")
    ] = TOOLKIT_LIST_LIMIT,
):
    """List customer toolkit modules imported into the current tenant."""
    await _require_toolkit_admin(current_user)
    # Modules are grouped from their tool rows, so the cap applies to the grouped modules.
    return (await list_customer_toolkits())[:limit]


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
        raise ApiError(404, ErrorCode.TOOLKIT_NOT_FOUND, str(exc)) from exc
    return ToolkitExportResponse.model_validate(payload)


@router.delete("/{module_name}", response_model=ToolkitUninstallResponse, dependencies=[_TOOLKIT_WRITE_GATE])
async def uninstall_toolkit(
    module_name: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ToolkitUninstallResponse:
    """Remove all tools imported from a customer toolkit module."""
    _require_customer_toolkits_enabled()
    try:
        result = await uninstall_customer_toolkit(module_name, principal=current_user)
    except CustomerToolkitError as exc:
        raise ApiError(404, ErrorCode.TOOLKIT_NOT_FOUND, str(exc)) from exc

    await invalidate_tenant_runtime_caches(tools=True, operation="toolkit uninstall")
    return ToolkitUninstallResponse(module_name=result.module_name, removed_tools=result.removed_tools)
