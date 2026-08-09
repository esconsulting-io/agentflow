"""Tenant provisioning API.

This is a control-plane endpoint: it must not resolve a tenant-scoped
database connection before provisioning because the tenant database may not
exist yet.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.database.tenant_provisioning import TenantProvisioner

router = APIRouter(tags=["tenant"])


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


class TenantDeprovisionRequest(BaseModel):
    """Options for a tenant deprovisioning run."""

    confirm_tenant: str
    force: bool = False


class TenantDeprovisionResponse(BaseModel):
    tenant: str
    database_dropped: bool
    s3_bucket: str | None
    s3_bucket_deleted: bool


@router.post(
    "/tenants/{tenant}/provision",
    summary="Provision the authenticated tenant database",
    response_model=TenantProvisionResponse,
)
async def provision_tenant(
    tenant: str,
    request: TenantProvisionRequest = Body(default_factory=TenantProvisionRequest),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantProvisionResponse:
    """Create, migrate, and bootstrap the authenticated tenant database."""
    await require_tenant_admin_principal(
        current_principal,
        detail="Tenant admin permission required for tenant provisioning.",
    )

    if tenant != current_principal.tenant_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant provisioning target must match the authenticated tenant.",
        )

    provisioner = TenantProvisioner()

    try:
        result = await provisioner.provision_tenant(
            tenant=tenant,
            run_migrations=request.run_migrations,
            seed_data=request.seed_data,
            provision_s3_bucket=request.provision_s3_bucket,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    return TenantProvisionResponse(**result)


@router.get(
    "/tenants/{tenant}/provisioning-status",
    summary="Check whether a tenant database exists",
    response_model=TenantProvisionStatusResponse,
)
async def get_tenant_provisioning_status(
    tenant: str,
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantProvisionStatusResponse:
    """Return tenant database readiness without opening a tenant-scoped DB connection."""
    await require_tenant_admin_principal(
        current_principal,
        detail="Tenant admin permission required for tenant provisioning status.",
    )

    if tenant != current_principal.tenant_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant provisioning status target must match the authenticated tenant.",
        )

    try:
        database_exists = await TenantProvisioner().database_exists(tenant)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from None

    return TenantProvisionStatusResponse(
        tenant=tenant,
        database_exists=database_exists,
        provisioned=database_exists,
    )


@router.delete(
    "/tenants/{tenant}",
    summary="Deprovision the authenticated tenant resources",
    response_model=TenantDeprovisionResponse,
)
async def deprovision_tenant(
    tenant: str,
    request: TenantDeprovisionRequest = Body(...),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantDeprovisionResponse:
    """Delete the authenticated tenant bucket and database after an exact confirmation."""
    await require_tenant_admin_principal(
        current_principal,
        detail="Tenant admin permission required for tenant deprovisioning.",
    )

    if tenant != current_principal.tenant_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant deprovisioning target must match the authenticated tenant.",
        )
    if request.confirm_tenant != tenant:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm_tenant must exactly match the tenant path parameter.",
        )

    provisioner = TenantProvisioner()
    try:
        result = await provisioner.deprovision_tenant(tenant=tenant, force=request.force)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    if not result.resources_deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant database not found")
    return TenantDeprovisionResponse(
        tenant=result.tenant,
        database_dropped=result.database_dropped,
        s3_bucket=result.s3_bucket,
        s3_bucket_deleted=result.s3_bucket_deleted,
    )
