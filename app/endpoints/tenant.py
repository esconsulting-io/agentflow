"""
Tenant management endpoints for provisioning and status checks.

These endpoints should be admin-only and typically called by:
- The main Syncly application when a new tenant signs up
- CI/CD pipelines for staging/testing environments
- Admin scripts for debugging
"""

import os
import secrets

from fastapi import APIRouter, Depends, HTTPException, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.tenant_provisioning import TenantProvisioner
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_admin_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False)


async def _require_admin_key(key: str | None = Security(_admin_key_header)) -> str:
    """Verify the request carries a valid admin API key."""
    expected = os.getenv("ADMIN_API_KEY")
    if not expected:
        raise HTTPException(status_code=503, detail="Admin endpoints not configured (ADMIN_API_KEY not set)")
    if not key or not secrets.compare_digest(key, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing admin API key")
    return key


router = APIRouter(
    prefix="/admin/tenant",
    tags=["admin", "tenant"],
    dependencies=[Depends(_require_admin_key)],
)


class TenantProvisionRequest(BaseModel):
    """Request model for tenant provisioning."""

    tenant: str
    run_migrations: bool = True
    seed_data: bool = True


class TenantProvisionResponse(BaseModel):
    """Response model for tenant provisioning."""

    tenant: str
    database_created: bool
    migrations_run: bool
    data_seeded: bool
    errors: list[str]


class TenantStatusResponse(BaseModel):
    """Response model for tenant status check."""

    tenant: str
    database_exists: bool
    agent_count: int | None = None
    tool_count: int | None = None


def _restore_tenant_context(
    original_env_tenant: str | None,
    original_context_tenant: str | None,
) -> None:
    if original_env_tenant is not None:
        os.environ["TENANT"] = original_env_tenant
    else:
        os.environ.pop("TENANT", None)
    set_current_tenant(original_context_tenant)


@router.post("/provision", response_model=TenantProvisionResponse)
async def provision_tenant(request: TenantProvisionRequest):
    """
    Provision a new tenant database with schema and seed data.

    This endpoint:
    1. Creates a new PostgreSQL database for the tenant
    2. Runs all Alembic migrations
    3. Seeds system agents, relationships, and tools

    Should be called once when a new tenant signs up in the main Syncly app.
    """
    try:
        provisioner = TenantProvisioner()
        result = await provisioner.provision_tenant(
            tenant=request.tenant,
            run_migrations=request.run_migrations,
            seed_data=request.seed_data,
        )
        return TenantProvisionResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Tenant provisioning failed: {e}")
        raise HTTPException(status_code=500, detail=f"Provisioning failed: {str(e)}") from e


@router.get("/status/{tenant}", response_model=TenantStatusResponse)
async def get_tenant_status(tenant: str):
    """
    Check if a tenant database exists and get basic stats.

    Useful for:
    - Health checks
    - Debugging provisioning issues
    - Verifying tenant setup before enabling access
    """
    try:
        provisioner = TenantProvisioner()
        exists = await provisioner.database_exists(tenant)

        response = TenantStatusResponse(
            tenant=tenant,
            database_exists=exists,
        )

        if exists:
            # Get counts from the tenant database
            from sqlalchemy import text

            from framework.database.connection import get_database

            original_env_tenant = os.environ.get("TENANT")
            original_context_tenant = get_current_tenant()
            os.environ["TENANT"] = tenant
            set_current_tenant(tenant)

            try:
                db = await get_database()
                async with db.async_session_factory() as session:
                    counts = await session.execute(
                        text("SELECT (SELECT COUNT(*) FROM agents), (SELECT COUNT(*) FROM tools)")
                    )
                    row = counts.one()
                    response.agent_count = row[0]
                    response.tool_count = row[1]
            finally:
                _restore_tenant_context(original_env_tenant, original_context_tenant)

        return response

    except Exception as e:
        logger.error(f"Failed to get tenant status: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/sync/{tenant}")
async def sync_tenant_data(tenant: str):
    """
    Re-sync code-defined agents and tools to an existing tenant.

    Use this when:
    - Deploying new agent/tool definitions
    - Fixing a tenant with missing data
    - After schema migrations that add new system entities
    """
    from scripts.sync_code_to_db import _run

    original_env_tenant = os.environ.get("TENANT")
    original_context_tenant = get_current_tenant()
    os.environ["TENANT"] = tenant
    set_current_tenant(tenant)

    try:
        await _run(sync_agents=True, sync_tools=True, rebuild_relationships=False)
        return {"status": "success", "tenant": tenant}
    except Exception as e:
        logger.error(f"Sync failed for tenant '{tenant}': {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        _restore_tenant_context(original_env_tenant, original_context_tenant)
