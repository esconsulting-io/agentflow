"""Tenant provisioning API.

This is a control-plane endpoint: it must not resolve a tenant-scoped
database connection before provisioning because the tenant database may not
exist yet.
"""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, machine_only_scope, machine_scope
from agentflow_core.app.endpoints.principal_guards import (
    require_scoped_machine_principal,
    require_tenant_admin_principal,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.config.settings import settings
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.database.tenant_provisioning_jobs import enqueue_provisioning, provisioning_operation_status
from agentflow_core.database.tenant_provisioning_state import ProvisioningBusy
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()
router = APIRouter(tags=["tenant"])
internal_router = APIRouter(prefix="/internal", tags=["tenant"])


class TenantProvisionRequest(BaseModel):
    """Options for a tenant provisioning run."""

    run_migrations: bool = True
    seed_data: bool = True
    provision_s3_bucket: bool = True


class TenantProvisionResponse(BaseModel):
    tenant: str
    database_created: bool
    migrations_run: bool
    data_seeded: bool
    s3_bucket: str | None = None
    s3_bucket_created: bool = False
    errors: list[str] = []


class TenantProvisionStatusResponse(BaseModel):
    tenant: str
    database_exists: bool
    provisioned: bool


class TenantProvisionAcceptedResponse(BaseModel):
    tenant: str
    operation_id: str
    status: Literal["queued", "running", "failed", "completed"]


class TenantProvisionOperationResponse(BaseModel):
    tenant: str
    operation_id: str
    status: Literal["queued", "running", "failed", "completed"]
    phase: str
    error_code: str | None = None
    result: TenantProvisionResponse | None = None


class TenantDeprovisionRequest(BaseModel):
    """Options for a tenant deprovisioning run."""

    confirm_tenant: str
    force: bool = False


class TenantDeprovisionResponse(BaseModel):
    tenant: str
    database_dropped: bool
    s3_bucket: str | None
    s3_bucket_deleted: bool


@internal_router.post(
    "/tenants/{tenant}/provision",
    summary="Provision the authenticated tenant database",
    response_model=TenantProvisionResponse,
    responses={202: {"model": TenantProvisionAcceptedResponse}},
)
async def provision_tenant(
    tenant: str,
    request: TenantProvisionRequest = Body(default_factory=TenantProvisionRequest),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope("agentflow:tenants:provision"), principal=Depends(get_current_principal)
    ),
    prefer: str | None = Header(default=None),
) -> TenantProvisionResponse | JSONResponse:
    """Create, migrate, and bootstrap the authenticated tenant database."""

    if tenant != current_principal.tenant_name:
        raise ApiError(
            403, ErrorCode.TENANT_CONTEXT_MISMATCH, "Tenant provisioning target must match the authenticated tenant."
        )

    provisioner = TenantProvisioner()

    try:
        if settings.AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED:
            accepted = await enqueue_provisioning(provisioner, tenant, request.model_dump())
            location = f"/internal/tenants/{tenant}/provision-operation"
            if isinstance(prefer, str) and any(item.strip().lower() == "respond-async" for item in prefer.split(",")):
                return JSONResponse(
                    status_code=202,
                    content=TenantProvisionAcceptedResponse(**accepted).model_dump(),
                    headers={"Preference-Applied": "respond-async", "Retry-After": "1", "Location": location},
                )
            # Synchronous clients wait for the same durable operation that outlives a disconnected request.
            while True:
                try:
                    receipt = await provisioning_operation_status(provisioner, tenant)
                except LookupError as error:
                    raise ProvisioningBusy("Provisioning operation is no longer available") from error
                if receipt["operation_id"] != accepted["operation_id"]:
                    raise ProvisioningBusy("Provisioning operation was superseded")
                if receipt["status"] == "completed":
                    return TenantProvisionResponse.model_validate(receipt["result"])
                if receipt["status"] == "failed":
                    raise ApiError(
                        503,
                        ErrorCode.TENANT_PROVISIONING_FAILED,
                        "Tenant provisioning failed",
                        headers={"Location": location},
                    )
                await asyncio.sleep(1)
        result = await provisioner.provision_tenant(
            tenant=tenant,
            run_migrations=request.run_migrations,
            seed_data=request.seed_data,
            provision_s3_bucket=request.provision_s3_bucket,
        )
    except ProvisioningBusy as exc:
        raise ApiError(409, ErrorCode.TENANT_PROVISIONING_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TENANT_PROVISIONING_INVALID, str(exc)) from None

    return TenantProvisionResponse(**result)


@router.get(
    "/tenants/{tenant}/provisioning-status",
    summary="Check tenant database existence and provisioning readiness",
    response_model=TenantProvisionStatusResponse,
)
async def get_tenant_provisioning_status(
    tenant: str,
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantProvisionStatusResponse:
    """Return tenant database readiness without opening a tenant-scoped DB connection."""
    try:
        await require_tenant_admin_principal(
            current_principal, detail="Tenant admin permission required for tenant provisioning status."
        )
    except HTTPException as error:
        if error.status_code != 403:
            raise
        require_scoped_machine_principal(
            current_principal,
            required_scope="agentflow:tenants:provision",
            detail="Provisioning status requires tenant-admin or scoped machine authority.",
        )

    if tenant != current_principal.tenant_name:
        raise ApiError(
            403,
            ErrorCode.TENANT_CONTEXT_MISMATCH,
            "Tenant provisioning status target must match the authenticated tenant.",
        )

    try:
        database_exists, provisioned = await TenantProvisioner().provisioning_status(tenant)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TENANT_PROVISIONING_INVALID, str(exc)) from None
    except RuntimeError:
        logger.warning(
            "Tenant provisioning status unavailable", event="tenant.provisioning_status_unavailable", exc_info=True
        )
        raise ApiError(
            503,
            ErrorCode.TENANT_STATUS_UNAVAILABLE,
            "Tenant provisioning status is temporarily unavailable. Try again shortly.",
        ) from None

    return TenantProvisionStatusResponse(
        tenant=tenant,
        database_exists=database_exists,
        provisioned=provisioned,
    )


@internal_router.get("/tenants/{tenant}/provision-operation", response_model=TenantProvisionOperationResponse)
async def get_provisioning_operation(
    tenant: str,
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantProvisionOperationResponse:
    require_scoped_machine_principal(
        current_principal,
        required_scope="agentflow:tenants:provision",
        detail="Provisioning operations require scoped machine authority.",
    )
    if tenant != current_principal.tenant_name:
        raise ApiError(
            403, ErrorCode.TENANT_CONTEXT_MISMATCH, "Provisioning operation target must match the authenticated tenant."
        )
    try:
        return TenantProvisionOperationResponse(**await provisioning_operation_status(TenantProvisioner(), tenant))
    except LookupError:
        raise ApiError(
            404, ErrorCode.TENANT_OPERATION_NOT_FOUND, "No asynchronous provisioning operation exists."
        ) from None


@internal_router.delete(
    "/tenants/{tenant}",
    summary="Deprovision the authenticated tenant resources",
    response_model=TenantDeprovisionResponse,
)
async def deprovision_tenant(
    tenant: str,
    request: TenantDeprovisionRequest = Body(...),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_only_scope("agentflow:tenants:deprovision"), principal=Depends(get_current_principal)
    ),
) -> TenantDeprovisionResponse:
    """Delete the authenticated tenant bucket and database after an exact confirmation."""

    if tenant != current_principal.tenant_name:
        raise ApiError(
            403, ErrorCode.TENANT_CONTEXT_MISMATCH, "Tenant deprovisioning target must match the authenticated tenant."
        )
    if request.confirm_tenant != tenant:
        raise ApiError(
            400, ErrorCode.TENANT_CONFIRMATION_MISMATCH, "confirm_tenant must exactly match the tenant path parameter."
        )

    provisioner = TenantProvisioner()
    try:
        result = await provisioner.deprovision_tenant(tenant=tenant, force=request.force)
    except ProvisioningBusy as exc:
        raise ApiError(409, ErrorCode.TENANT_DELETION_CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TENANT_DELETION_INVALID, str(exc)) from None

    if not result.resources_deleted:
        raise ApiError(404, ErrorCode.TENANT_DATABASE_NOT_FOUND, "Tenant database not found")
    return TenantDeprovisionResponse(
        tenant=result.tenant,
        database_dropped=result.database_dropped,
        s3_bucket=result.s3_bucket,
        s3_bucket_deleted=result.s3_bucket_deleted,
    )
