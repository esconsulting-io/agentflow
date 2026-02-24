"""
Tenant management endpoints for provisioning and status checks.

These endpoints should be admin-only and typically called by:
- The main Syncly application when a new tenant signs up
- CI/CD pipelines for staging/testing environments
- Admin scripts for debugging
"""

import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel

from framework.database.connection import get_current_tenant, set_current_tenant
from framework.database.tenant_provisioning import TenantProvisioner
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

router = APIRouter(prefix="/admin/tenant", tags=["admin", "tenant"])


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
    agent_count: Optional[int] = None
    tool_count: Optional[int] = None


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
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Tenant provisioning failed: {e}")
        raise HTTPException(status_code=500, detail=f"Provisioning failed: {str(e)}")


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
            from framework.database.connection import get_database
            from sqlalchemy import text

            original_env_tenant = os.environ.get("TENANT")
            original_context_tenant = get_current_tenant()
            os.environ["TENANT"] = tenant
            set_current_tenant(tenant)

            try:
                db = await get_database()
                async with db.async_session_factory() as session:
                    agents = await session.execute(text("SELECT COUNT(*) FROM agents"))
                    response.agent_count = agents.scalar()
                    
                    tools = await session.execute(text("SELECT COUNT(*) FROM tools"))
                    response.tool_count = tools.scalar()
            finally:
                _restore_tenant_context(original_env_tenant, original_context_tenant)

        return response
        
    except Exception as e:
        logger.error(f"Failed to get tenant status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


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
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _restore_tenant_context(original_env_tenant, original_context_tenant)
