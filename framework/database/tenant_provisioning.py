"""
Tenant Provisioning Service for AgentFlow.

Architecture:
- Each tenant gets their own PostgreSQL database
- Database name = tenant name (matching Syncly pattern)
- Alembic migrations are run on the new database
- Default data (system agents) is seeded

Usage:
    from framework.database.tenant_provisioning import TenantProvisioner
    
    provisioner = TenantProvisioner()
    await provisioner.provision_tenant("acme-corp")
"""

import os
import asyncio
from urllib.parse import quote_plus
from typing import Optional

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from framework.database.connection import get_current_tenant, set_current_tenant
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class TenantProvisioner:
    """
    Service for provisioning new tenant databases.
    """
    
    def __init__(self):
        """Initialize the provisioner with connection parameters."""
        self.host = os.environ.get("POSTGRES_HOST", "localhost")
        self.port = int(os.environ.get("POSTGRES_PORT", "5432"))
        self.username = os.environ.get("POSTGRES_USER", "postgres")
        self.password = os.environ.get("POSTGRES_PASSWORD", "")
        self.admin_database = os.environ.get("POSTGRES_ADMIN_DB", "postgres")
    
    def _get_admin_connection_string(self) -> str:
        """Get connection string for admin database (to create new databases)."""
        encoded_password = quote_plus(self.password)
        return (
            f"postgresql+asyncpg://{self.username}:{encoded_password}"
            f"@{self.host}:{self.port}/{self.admin_database}"
        )
    
    def _get_tenant_connection_string(self, tenant: str) -> str:
        """Get connection string for a specific tenant database."""
        encoded_password = quote_plus(self.password)
        return (
            f"postgresql+asyncpg://{self.username}:{encoded_password}"
            f"@{self.host}:{self.port}/{tenant}"
        )
    
    async def database_exists(self, tenant: str) -> bool:
        """Check if a database already exists for the tenant."""
        try:
            conn = await asyncpg.connect(
                host=self.host,
                port=self.port,
                user=self.username,
                password=self.password,
                database=self.admin_database,
            )
            try:
                result = await conn.fetchval(
                    "SELECT 1 FROM pg_database WHERE datname = $1",
                    tenant
                )
                return result is not None
            finally:
                await conn.close()
        except Exception as e:
            logger.error(f"Failed to check if database exists for tenant '{tenant}': {e}")
            raise
    
    async def create_database(self, tenant: str) -> bool:
        """
        Create a new PostgreSQL database for a tenant.
        
        Args:
            tenant: The tenant name (becomes the database name)
            
        Returns:
            True if database was created, False if it already existed
        """
        # Validate tenant name (must be a valid PostgreSQL identifier)
        if not tenant or not tenant.replace("-", "").replace("_", "").isalnum():
            raise ValueError(
                f"Invalid tenant name '{tenant}'. "
                "Must contain only alphanumeric characters, hyphens, and underscores."
            )
        
        # Check if database already exists
        if await self.database_exists(tenant):
            logger.info(f"Database for tenant '{tenant}' already exists")
            return False
        
        try:
            # Connect to admin database to create new database
            # Note: CREATE DATABASE cannot be run inside a transaction block
            conn = await asyncpg.connect(
                host=self.host,
                port=self.port,
                user=self.username,
                password=self.password,
                database=self.admin_database,
            )
            try:
                # Create database with proper escaping
                # asyncpg doesn't support parameterized DDL, so we use format
                # but the tenant name is validated above
                await conn.execute(f'CREATE DATABASE "{tenant}"')
                logger.info(f"Created database for tenant '{tenant}'")
                return True
            finally:
                await conn.close()
                
        except Exception as e:
            logger.error(f"Failed to create database for tenant '{tenant}': {e}")
            raise
    
    async def run_migrations(self, tenant: str) -> None:
        """
        Run Alembic migrations on the tenant's database.
        
        Args:
            tenant: The tenant name (database name)
        """
        import subprocess
        import sys
        
        try:
            # Get the path to alembic.ini (relative to agentflow directory)
            agentflow_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            alembic_ini = os.path.join(agentflow_dir, "alembic.ini")
            
            # Set DATABASE_URL for the tenant's database
            connection_string = self._get_tenant_connection_string(tenant)
            # Convert asyncpg URL to sync URL for Alembic
            sync_url = connection_string.replace("postgresql+asyncpg://", "postgresql://")
            
            env = os.environ.copy()
            env["DATABASE_URL"] = sync_url
            
            # Run alembic upgrade head
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "-c", alembic_ini, "upgrade", "head"],
                cwd=agentflow_dir,
                env=env,
                capture_output=True,
                text=True,
            )
            
            if result.returncode != 0:
                logger.error(f"Alembic migration failed for tenant '{tenant}': {result.stderr}")
                raise RuntimeError(f"Migration failed: {result.stderr}")
            
            logger.info(f"Ran migrations for tenant '{tenant}'")
            
        except Exception as e:
            logger.error(f"Failed to run migrations for tenant '{tenant}': {e}")
            raise
    
    async def seed_default_data(self, tenant: str) -> None:
        """
        Seed default data (system agents, tools, and relationships) into the tenant's database.
        
        This calls the seed scripts that:
        1. Create system agents (MainAgent, SalesforceAgent, etc.)
        2. Create agent_subagents relationships
        3. Create tools and agent_tools assignments
        
        Args:
            tenant: The tenant name (database name)
        """
        import os
        
        # Ensure both env and context tenant are set for DB resolution.
        original_tenant = os.environ.get("TENANT")
        original_context_tenant = get_current_tenant()
        os.environ["TENANT"] = tenant
        set_current_tenant(tenant)
        
        try:
            # Import seed functions from scripts
            from scripts.seed_system_agents import seed_agents
            from scripts.seed_system_tools import seed_tools
            
            # Step 1: Seed system agents and their relationships
            logger.info(f"Seeding system agents for tenant '{tenant}'...")
            agent_result = await seed_agents(
                dry_run=False,
                sync_relationships=True,
                rebuild_relationships=False,
            )
            logger.info(f"Agent seeding result: {agent_result.get('agents_seeded', 0)} agents, "
                       f"{agent_result.get('relationships_created', 0)} relationships")
            
            # Step 2: Seed system tools and assign to agents
            logger.info(f"Seeding system tools for tenant '{tenant}'...")
            tool_result = await seed_tools()
            logger.info(f"Tool seeding result: {tool_result.get('tools_seeded', 0)} tools created")
            
            logger.info(f"Successfully seeded default data for tenant '{tenant}'")
            
        except ImportError as e:
            logger.warning(f"Seed scripts not available for tenant '{tenant}': {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to seed default data for tenant '{tenant}': {e}")
            raise
        finally:
            # Restore original TENANT value
            if original_tenant is not None:
                os.environ["TENANT"] = original_tenant
            elif "TENANT" in os.environ:
                del os.environ["TENANT"]
            set_current_tenant(original_context_tenant)
    
    async def provision_tenant(
        self,
        tenant: str,
        run_migrations: bool = True,
        seed_data: bool = True,
    ) -> dict:
        """
        Full tenant provisioning workflow.
        
        1. Create PostgreSQL database
        2. Run Alembic migrations
        3. Seed default data
        
        Args:
            tenant: The tenant name (becomes the database name)
            run_migrations: Whether to run Alembic migrations
            seed_data: Whether to seed default data
            
        Returns:
            Dictionary with provisioning status
        """
        result = {
            "tenant": tenant,
            "database_created": False,
            "migrations_run": False,
            "data_seeded": False,
            "errors": [],
        }
        
        try:
            # Step 1: Create database
            result["database_created"] = await self.create_database(tenant)
            
            # Step 2: Run migrations
            if run_migrations:
                try:
                    await self.run_migrations(tenant)
                    result["migrations_run"] = True
                except Exception as e:
                    result["errors"].append(f"Migration error: {e}")
            
            # Step 3: Seed default data
            if seed_data and result["migrations_run"]:
                try:
                    await self.seed_default_data(tenant)
                    result["data_seeded"] = True
                except Exception as e:
                    result["errors"].append(f"Seeding error: {e}")
            
            logger.info(f"Tenant provisioning complete for '{tenant}': {result}")
            return result
            
        except Exception as e:
            result["errors"].append(f"Provisioning error: {e}")
            logger.error(f"Tenant provisioning failed for '{tenant}': {e}")
            return result
    
    async def deprovision_tenant(self, tenant: str, force: bool = False) -> bool:
        """
        Remove a tenant's database (use with caution!).
        
        Args:
            tenant: The tenant name (database name)
            force: If True, terminates existing connections before dropping
            
        Returns:
            True if database was dropped
        """
        if not await self.database_exists(tenant):
            logger.warning(f"Database for tenant '{tenant}' does not exist")
            return False
        
        try:
            conn = await asyncpg.connect(
                host=self.host,
                port=self.port,
                user=self.username,
                password=self.password,
                database=self.admin_database,
            )
            try:
                if force:
                    # Terminate existing connections
                    await conn.execute(f"""
                        SELECT pg_terminate_backend(pg_stat_activity.pid)
                        FROM pg_stat_activity
                        WHERE pg_stat_activity.datname = '{tenant}'
                        AND pid <> pg_backend_pid()
                    """)
                
                await conn.execute(f'DROP DATABASE "{tenant}"')
                logger.info(f"Dropped database for tenant '{tenant}'")
                return True
            finally:
                await conn.close()
                
        except Exception as e:
            logger.error(f"Failed to drop database for tenant '{tenant}': {e}")
            raise


# Convenience function for use in Lambda/serverless contexts
async def provision_tenant_handler(event: dict) -> dict:
    """
    Lambda-style handler for tenant provisioning.
    
    Can be invoked via AWS Lambda, or called directly.
    
    Args:
        event: Dictionary with tenant provisioning parameters
            - tenant: Required, the tenant name
            - run_migrations: Optional, default True
            - seed_data: Optional, default True
            
    Returns:
        Provisioning result dictionary
    """
    tenant = event.get("tenant")
    if not tenant:
        return {"error": "tenant is required"}
    
    provisioner = TenantProvisioner()
    return await provisioner.provision_tenant(
        tenant=tenant,
        run_migrations=event.get("run_migrations", True),
        seed_data=event.get("seed_data", True),
    )


# CLI entry point
if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="Provision a new tenant database")
    parser.add_argument("tenant", help="Tenant name (becomes database name)")
    parser.add_argument("--no-migrations", action="store_true", help="Skip running migrations")
    parser.add_argument("--no-seed", action="store_true", help="Skip seeding default data")
    parser.add_argument("--drop", action="store_true", help="Drop the tenant database instead")
    parser.add_argument("--force", action="store_true", help="Force drop (terminate connections)")
    
    args = parser.parse_args()
    
    async def main():
        provisioner = TenantProvisioner()
        
        if args.drop:
            result = await provisioner.deprovision_tenant(args.tenant, force=args.force)
            print(f"Dropped: {result}")
        else:
            result = await provisioner.provision_tenant(
                tenant=args.tenant,
                run_migrations=not args.no_migrations,
                seed_data=not args.no_seed,
            )
            print(f"Result: {result}")
    
    asyncio.run(main())
