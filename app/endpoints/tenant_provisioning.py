"""Tenant provisioning API.

This is a control-plane endpoint: it must not resolve a tenant-scoped
database connection before provisioning because the tenant database may not
exist yet.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_principal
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


@router.post(
    "/tenants/{tenant}/provision",
    summary="Provision the authenticated tenant database",
    response_model=TenantProvisionResponse,
)
async def provision_tenant(
    tenant: str,
    request: TenantProvisionRequest = Body(default_factory=TenantProvisionRequest),
    current_principal: Auth0User = Depends(get_current_principal),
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
