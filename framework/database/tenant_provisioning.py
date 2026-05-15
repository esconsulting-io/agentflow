"""
Tenant Provisioning Service for AgentFlow.

Architecture:
- Each tenant gets their own PostgreSQL database
- Database name = tenant name (matching core API pattern)
- Alembic migrations are run on the new database
- Default data (system agents) is seeded

Usage:
    from framework.database.tenant_provisioning import TenantProvisioner

    provisioner = TenantProvisioner()
    await provisioner.provision_tenant("acme-corp")
"""

import asyncio
import os
import subprocess
import sys

import asyncpg
from sqlalchemy.engine.url import URL, make_url

from framework.database.base import ASYNCPG_PGBOUNCER_CONNECT_ARGS
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _url_attr(url: URL | None, name: str):
    if url is None:
        return None
    return getattr(url, name)


def _first_env_value(*names: str) -> str | None:
    for name in names:
        if name in os.environ:
            return os.environ[name]
    return None


class TenantProvisioner:
    """
    Service for provisioning new tenant databases.
    """

    def __init__(self):
        """Initialize the provisioner with connection parameters."""
        database_url = os.environ.get("DATABASE_URL")
        parsed_url = make_url(database_url) if database_url else None

        self.host = (
            os.environ.get("POSTGRES_HOST") or os.environ.get("AURORA_ENDPOINT") or _url_attr(parsed_url, "host")
        )
        self.port = int(
            os.environ.get("POSTGRES_PORT") or os.environ.get("AURORA_PORT") or _url_attr(parsed_url, "port") or "5432"
        )
        self.username = (
            os.environ.get("POSTGRES_USER") or os.environ.get("AURORA_USERNAME") or _url_attr(parsed_url, "username")
        )
        self.password = _first_env_value("POSTGRES_PASSWORD", "AURORA_PASSWORD") or _url_attr(parsed_url, "password")
        self.admin_database = os.environ.get("POSTGRES_ADMIN_DB", "postgres")

        if not self.host or not self.username or self.password is None:
            raise RuntimeError(
                "Tenant provisioning database configuration is incomplete. Set POSTGRES_*, AURORA_*, "
                "or DATABASE_URL so the provisioner can connect to PostgreSQL."
            )

    def _build_connection_url(self, database: str, *, drivername: str = "postgresql+asyncpg") -> URL:
        """Build a tenant-scoped connection URL.

        Uses ``sqlalchemy.engine.url.URL.create`` so the password is properly
        percent-encoded (passwords containing ``@`` / ``/`` / ``:`` would
        otherwise corrupt a hand-built f-string DSN), matching the pattern
        used in ``framework/database/connection.py``.
        """
        return URL.create(
            drivername=drivername,
            username=self.username,
            password=self.password,
            host=self.host,
            port=self.port,
            database=database,
        )

    def _get_admin_connection_string(self) -> str:
        """Get connection string for admin database (to create new databases)."""
        return self._build_connection_url(self.admin_database).render_as_string(hide_password=False)

    def _get_tenant_connection_string(self, tenant: str) -> str:
        """Get connection string for a specific tenant database."""
        return self._build_connection_url(tenant).render_as_string(hide_password=False)

    async def database_exists(self, tenant: str) -> bool:
        """Check if a database already exists for the tenant."""
        try:
            conn = await asyncpg.connect(
                host=self.host,
                port=self.port,
                user=self.username,
                password=self.password,
                database=self.admin_database,
                **ASYNCPG_PGBOUNCER_CONNECT_ARGS,
            )
            try:
                result = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", tenant)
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
                f"Invalid tenant name '{tenant}'. Must contain only alphanumeric characters, hyphens, and underscores."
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
                **ASYNCPG_PGBOUNCER_CONNECT_ARGS,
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
        try:
            # Get the path to alembic.ini (relative to agentflow directory)
            agentflow_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            alembic_ini = os.path.join(agentflow_dir, "alembic.ini")

            # Alembic uses a sync driver, so swap drivername via URL.set rather
            # than string-replacing the scheme prefix on the asyncpg DSN.
            sync_url = self._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)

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
        Bootstrap system data (agents, tools, KBs, relationships) into the tenant's database.

        Uses the single idempotent bootstrap_tenant function that converges
        DB state to match code-defined system configuration.

        Args:
            tenant: The tenant name (database name)
        """
        original_tenant = os.environ.get("TENANT")
        original_context_tenant = get_current_tenant()
        os.environ["TENANT"] = tenant
        set_current_tenant(tenant)

        try:
            from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
            from framework.database.connection import get_database

            db = await get_database()
            if not db:
                raise RuntimeError(f"Could not connect to database for tenant '{tenant}'")

            logger.info(f"Bootstrapping system data for tenant '{tenant}'...")
            result = await bootstrap_tenant(db)

            logger.info(
                f"Bootstrap result for '{tenant}': {result.agents_upserted} agents, "
                f"{result.relationships_synced} relationships, {result.kbs_synced} KBs"
            )
            if result.warnings:
                for warning in result.warnings:
                    logger.warning(f"Bootstrap warning for '{tenant}': {warning}")

        except ImportError as e:
            logger.warning(f"Bootstrap module not available for tenant '{tenant}': {e}")
            raise
        except TenantBootstrapError as e:
            for err in e.result.errors:
                logger.error(f"Bootstrap error for '{tenant}': {err}")
            for warning in e.result.warnings:
                logger.warning(f"Bootstrap warning for '{tenant}': {warning}")
            logger.error(f"Failed to bootstrap system data for tenant '{tenant}': {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to bootstrap system data for tenant '{tenant}': {e}")
            raise
        finally:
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
        3. Seed default data via ``bootstrap_tenant`` (idempotent system-data sync)

        A ``bootstrap_tenant`` failure is propagated: the raised exception
        leaves the tenant DB on disk but marks the provisioning call as failed
        so callers do not treat a half-provisioned tenant as ready. Rollback
        is the caller's responsibility via ``deprovision_tenant``.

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

        # Step 1: Create database — raises on failure (nothing to roll back).
        result["database_created"] = await self.create_database(tenant)

        # Step 2: Run migrations — raises on failure so callers see a
        # half-provisioned tenant explicitly rather than via a quiet ``errors``
        # list that silently propagates into lazy-bootstrap on first request.
        if run_migrations:
            await self.run_migrations(tenant)
            result["migrations_run"] = True

        # Step 3: Bootstrap system data. Must be explicit (not lazy) so a crash
        # between "create DB" and "first request" cannot leave a tenant that
        # lazy-bootstrap later treats as fresh.
        if seed_data and result["migrations_run"]:
            await self.seed_default_data(tenant)
            result["data_seeded"] = True

        logger.info(f"Tenant provisioning complete for '{tenant}': {result}")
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
                **ASYNCPG_PGBOUNCER_CONNECT_ARGS,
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
