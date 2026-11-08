"""
Tenant Provisioning Service for AgentFlow.

Architecture:
- Each tenant gets their own PostgreSQL database
- Database name = tenant name (matching core API pattern)
- Each tenant gets their own S3 bucket for attachments, KB files, and toolkits
- Alembic migrations are run on the new database
- Default data (system agents) is seeded

Usage:
    from framework.database.tenant_provisioning import TenantProvisioner

    provisioner = TenantProvisioner()
    await provisioner.provision_tenant("acme-corp")
"""

import asyncio
from dataclasses import dataclass
import json
import os
import sys

import asyncpg
import psycopg
from psycopg import sql
from sqlalchemy.engine.url import URL, make_url

from framework.database.base import asyncpg_pgbouncer_connect_args, db_pgbouncer_mode_enabled
from framework.database.connection import tenant_context, validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()


@dataclass(frozen=True)
class TenantDeprovisionResult:
    """Resources removed by one retry-safe tenant deprovision attempt."""

    tenant: str
    database_dropped: bool
    s3_bucket: str | None
    s3_bucket_deleted: bool

    @property
    def resources_deleted(self) -> bool:
        return self.database_dropped or self.s3_bucket_deleted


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

    # Keep database-level maintenance on explicit factories separate from ordinary tenant connections.
    _admin_asyncpg_connect = staticmethod(asyncpg.connect)
    _admin_psycopg_async_connect = staticmethod(psycopg.AsyncConnection.connect)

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
        tenant = validate_tenant_name(tenant)
        return self._build_connection_url(tenant).render_as_string(hide_password=False)

    async def _connect_admin_database(self) -> psycopg.AsyncConnection:
        """Open an autocommit admin connection for database-level DDL."""
        return await self._admin_psycopg_async_connect(
            host=self.host,
            port=self.port,
            user=self.username,
            password=self.password,
            dbname=self.admin_database,
            autocommit=True,
        )

    async def database_exists(self, tenant: str) -> bool:
        """Check if a database already exists for the tenant."""
        tenant = validate_tenant_name(tenant)
        conn = await self._admin_asyncpg_connect(
            host=self.host,
            port=self.port,
            user=self.username,
            password=self.password,
            database=self.admin_database,
            **asyncpg_pgbouncer_connect_args(db_pgbouncer_mode_enabled()),
        )
        try:
            result = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", tenant)
            return result is not None
        finally:
            await conn.close()

    async def create_database(self, tenant: str) -> bool:
        """
        Create a new PostgreSQL database for a tenant.

        Args:
            tenant: The tenant name (becomes the database name)

        Returns:
            True if database was created, False if it already existed
        """
        tenant = validate_tenant_name(tenant)

        # Check if database already exists
        if await self.database_exists(tenant):
            logger.info(f"Database for tenant '{tenant}' already exists")
            return False

        # CREATE DATABASE cannot run inside a transaction block.
        conn = await self._connect_admin_database()
        try:
            create_database_sql = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(tenant))
            await conn.execute(create_database_sql)
            logger.info(f"Created database for tenant '{tenant}'")
            return True
        finally:
            await conn.close()

    async def run_migrations(self, tenant: str) -> None:
        """
        Run the same core-first migration plan used by deployment tasks.

        Args:
            tenant: The tenant name (database name)
        """
        tenant = validate_tenant_name(tenant)
        agentflow_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

        # Alembic uses a sync driver, so swap drivername via URL.set rather
        # than string-replacing the scheme prefix on the asyncpg DSN.
        sync_url = self._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)

        env = os.environ.copy()
        env["DATABASE_URL"] = sync_url

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "scripts/db_migrate.py",
            "--migrations-only",
            cwd=agentflow_dir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await proc.communicate()
        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            logger.error(f"Migration plan failed for tenant '{tenant}': {stderr}")
            raise RuntimeError(f"Migration failed: {redact_text(stderr)}")
        logger.debug(f"Ran migrations for tenant '{tenant}': {stdout.strip()}")

    async def seed_default_data(self, tenant: str) -> None:
        """
        Bootstrap system data (agents, tools, KBs, relationships) into the tenant's database.

        Uses the single idempotent bootstrap_tenant function that converges
        DB state to match code-defined system configuration.

        Args:
            tenant: The tenant name (database name)
        """
        tenant = validate_tenant_name(tenant)

        try:
            from framework.bootstrap.tenant_bootstrap import (
                TenantBootstrapDeferred,
                TenantBootstrapError,
                bootstrap_tenant,
            )
            from framework.database.connection import get_database

            async with tenant_context(tenant):
                db = await get_database()
                if not db:
                    raise RuntimeError(f"Could not connect to database for tenant '{tenant}'")

                logger.info(f"Bootstrapping system data for tenant '{tenant}'...")
                result = await bootstrap_tenant(db)
                if result.deferred:
                    raise TenantBootstrapDeferred(tenant)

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

    async def initialize_model_defaults(self, tenant: str) -> None:
        """Save current model defaults for a database created by this provision call.

        Historical migrations retain their original model snapshots. Call this
        only after migrating a newly created database so retries and existing
        tenants retain their saved selections. Failure uses the provisioner's
        existing caller-owned rollback contract.
        """
        from framework.extensions import load_configured_extensions
        from framework.llm.model_registry import get_default_enabled_model_ids

        tenant = validate_tenant_name(tenant)
        load_configured_extensions()
        # Provisioning may target a different server from the runtime DB registry.
        connection = await asyncpg.connect(
            self._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False),
            **asyncpg_pgbouncer_connect_args(db_pgbouncer_mode_enabled()),
        )
        try:
            async with connection.transaction():
                row_id = await connection.fetchval(
                    """
                    UPDATE tenant_config
                    SET llm_enabled_models = $1::jsonb, updated_at = NOW()
                    WHERE id = '00000000-0000-0000-0000-000000000001'
                    RETURNING id
                    """,
                    json.dumps(get_default_enabled_model_ids()),
                )
                if row_id is None:
                    raise RuntimeError("Tenant configuration row is missing after migrations.")
        finally:
            await connection.close()

    async def provision_s3_bucket(
        self,
        tenant: str,
        *,
        temp_object_retention_days: int | None = None,
        create_if_missing: bool = True,
        reconcile_bucket_hardening: bool = True,
        configure_temp_lifecycle: bool | None = None,
    ) -> tuple[str, bool]:
        """Provision the tenant-scoped S3 bucket used by AgentFlow file storage."""
        tenant = validate_tenant_name(tenant)

        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service(tenant)
        bucket_created = await s3_service.ensure_bucket_provisioned(
            temp_object_retention_days=temp_object_retention_days,
            create_if_missing=create_if_missing,
            reconcile_bucket_hardening=reconcile_bucket_hardening,
            configure_temp_lifecycle=configure_temp_lifecycle,
        )
        return s3_service.bucket_name, bucket_created

    async def deprovision_s3_bucket(self, tenant: str) -> tuple[str, bool]:
        """Permanently delete the tenant-scoped S3 bucket and its contents."""
        tenant = validate_tenant_name(tenant)

        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service(tenant)
        bucket_deleted = await s3_service.delete_bucket_and_all_objects()
        return s3_service.bucket_name, bucket_deleted

    async def provision_tenant(
        self,
        tenant: str,
        run_migrations: bool = True,
        seed_data: bool = True,
        provision_s3_bucket: bool = True,
    ) -> dict:
        """
        Full tenant provisioning workflow.

        1. Provision tenant S3 bucket
        2. Create PostgreSQL database
        3. Run Alembic migrations
        4. Seed default data via ``bootstrap_tenant`` (idempotent system-data sync)

        A ``bootstrap_tenant`` failure is propagated: the raised exception
        leaves the tenant DB on disk but marks the provisioning call as failed
        so callers do not treat a half-provisioned tenant as ready. Rollback
        is the caller's responsibility via ``deprovision_tenant``.

        Args:
            tenant: The tenant name (becomes the database name)
            run_migrations: Whether to run Alembic migrations
            seed_data: Whether to seed default data
            provision_s3_bucket: Whether to create/configure the tenant S3 bucket

        Returns:
            Dictionary with provisioning status
        """
        tenant = validate_tenant_name(tenant)
        result = {
            "tenant": tenant,
            "database_created": False,
            "migrations_run": False,
            "data_seeded": False,
            "s3_bucket": None,
            "s3_bucket_created": False,
            "errors": [],
        }

        # Step 1: Provision S3 first so naming or IAM failures do not leave a
        # newly-created database for a tenant that still cannot upload files.
        if provision_s3_bucket:
            result["s3_bucket"], result["s3_bucket_created"] = await self.provision_s3_bucket(tenant)

        # Step 2: Create database — raises on failure (nothing to roll back).
        result["database_created"] = await self.create_database(tenant)

        # Step 3: Run migrations — raises on failure so callers see a
        # half-provisioned tenant explicitly rather than via a quiet ``errors``
        # list that silently propagates into lazy-bootstrap on first request.
        if run_migrations:
            await self.run_migrations(tenant)
            result["migrations_run"] = True
            if result["database_created"]:
                await self.initialize_model_defaults(tenant)

        # Step 4: Bootstrap system data. Must be explicit (not lazy) so a crash
        # between "create DB" and "first request" cannot leave a tenant that
        # lazy-bootstrap later treats as fresh.
        if seed_data and result["migrations_run"]:
            await self.seed_default_data(tenant)
            result["data_seeded"] = True

        logger.info(f"Tenant provisioning complete for '{tenant}': {result}")
        return result

    async def deprovision_tenant(
        self,
        tenant: str,
        force: bool = False,
        deprovision_s3_bucket: bool = True,
    ) -> TenantDeprovisionResult:
        """
        Remove a tenant's S3 bucket and database (use with caution!).

        The database existence check is read-only and runs before either
        destructive step. S3 is then deleted before the database so an S3
        failure leaves the database intact and the full operation retryable.
        If the bucket is deleted but the database drop fails, a retry treats
        the absent bucket as an idempotent no-op and retries the database.

        Args:
            tenant: The tenant name (database name)
            force: If True, terminates existing connections before dropping
            deprovision_s3_bucket: Whether to permanently delete tenant S3 storage

        Returns:
            Per-resource deletion status for this attempt
        """
        tenant = validate_tenant_name(tenant)
        database_exists = await self.database_exists(tenant)
        s3_bucket = None
        s3_bucket_deleted = False
        if deprovision_s3_bucket:
            s3_bucket, s3_bucket_deleted = await self.deprovision_s3_bucket(tenant)

        if not database_exists:
            logger.warning(f"Database for tenant '{tenant}' does not exist")
            return TenantDeprovisionResult(
                tenant=tenant,
                database_dropped=False,
                s3_bucket=s3_bucket,
                s3_bucket_deleted=s3_bucket_deleted,
            )

        conn = await self._connect_admin_database()
        try:
            if force:
                # Terminate existing connections
                await conn.execute(
                    """
                    SELECT pg_terminate_backend(pg_stat_activity.pid)
                    FROM pg_stat_activity
                    WHERE pg_stat_activity.datname = %s
                    AND pid <> pg_backend_pid()
                """,
                    (tenant,),
                )

            drop_database_sql = sql.SQL("DROP DATABASE {}").format(sql.Identifier(tenant))
            await conn.execute(drop_database_sql)
            logger.info(f"Dropped database for tenant '{tenant}'")
            return TenantDeprovisionResult(
                tenant=tenant,
                database_dropped=True,
                s3_bucket=s3_bucket,
                s3_bucket_deleted=s3_bucket_deleted,
            )
        finally:
            await conn.close()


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
        provision_s3_bucket=event.get("provision_s3_bucket", True),
    )


# CLI entry point
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Provision a new tenant database")
    parser.add_argument("tenant", help="Tenant name (becomes database name)")
    parser.add_argument("--no-migrations", action="store_true", help="Skip running migrations")
    parser.add_argument("--no-seed", action="store_true", help="Skip seeding default data")
    parser.add_argument("--no-s3", action="store_true", help="Skip provisioning the tenant S3 bucket")
    parser.add_argument("--drop", action="store_true", help="Drop the tenant database instead")
    parser.add_argument("--force", action="store_true", help="Force drop (terminate connections)")

    args = parser.parse_args()

    async def main():
        provisioner = TenantProvisioner()

        if args.drop:
            result = await provisioner.deprovision_tenant(
                args.tenant,
                force=args.force,
                deprovision_s3_bucket=not args.no_s3,
            )
            print(f"Dropped: {result}")
        else:
            result = await provisioner.provision_tenant(
                tenant=args.tenant,
                run_migrations=not args.no_migrations,
                seed_data=not args.no_seed,
                provision_s3_bucket=not args.no_s3,
            )
            print(f"Result: {result}")

    asyncio.run(main())
