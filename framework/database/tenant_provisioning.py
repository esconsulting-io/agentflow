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
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
import json
import os
import sys

import asyncpg
import psycopg
from psycopg import sql
from sqlalchemy.engine.url import URL

from config import environment as envvars
from framework.database.base import asyncpg_pgbouncer_connect_args, db_pgbouncer_mode_enabled
from framework.database.connection import tenant_context, validate_tenant_name
from framework.database.schema_readiness import current_lineages
from framework.database.tenant_catalog import CATALOG_QUERY, catalog_lock_key, comment_statement, read_catalog
from framework.database.tenant_provisioning_state import (
    ProvisioningBusy,
    catalog_settings,
    provisioning_lock,
    read_receipt,
    write_receipt,
)
from framework.database_endpoint import DatabaseEndpoint
from framework.extensions.loader import load_configured_extensions
from framework.extensions.migrations import build_migration_plan
from framework.llm.model_registry import get_default_enabled_model_ids, get_image_generation_model_ids
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data, redact_text
from framework.services.s3_service import get_s3_service
from framework.tenant_discovery import excluded_tenant_database_names, register_migrated_tenant
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.subprocess_io import SubprocessOutputLimitError, communicate_bounded

logger = get_logger()
# Repository root, resolved once at import so migration runs do no path I/O on the event loop.
_AGENTFLOW_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Per-pipe cap on `scripts/db_migrate.py --migrations-only` output (Python logging, Alembic warnings, a traceback on
# failure). Migrating an empty database through every revision writes about 3 KB, so 4 MiB is only reached by a child
# that streams without end.
MIGRATION_OUTPUT_MAX_BYTES = 4 * 1024 * 1024


async def _communicate_migration(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    return await communicate_bounded(
        proc, None, max_stdout_bytes=MIGRATION_OUTPUT_MAX_BYTES, max_stderr_bytes=MIGRATION_OUTPUT_MAX_BYTES
    )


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


class TenantProvisioner:
    """
    Service for provisioning new tenant databases.
    """

    # Keep database-level maintenance on explicit factories separate from ordinary tenant connections.
    _admin_asyncpg_connect = staticmethod(asyncpg.connect)
    _admin_psycopg_async_connect = staticmethod(psycopg.AsyncConnection.connect)

    def __init__(self, *, on_maintenance_connect: Callable[[], None] | None = None):
        """Initialize the provisioner with connection parameters.

        ``on_maintenance_connect`` is called each time this provisioner opens a connection to the maintenance
        database, so a caller can observe how many it opens.
        """
        self._on_maintenance_connect = on_maintenance_connect
        self._endpoint = DatabaseEndpoint.from_env()
        url = self._endpoint.url
        self.host = url.host
        self.port = url.port or 5432
        self.username = url.username
        self.password = url.password
        self.admin_database = envvars.POSTGRES_ADMIN_DB.get("postgres")
        if not self.host or not self.username or self.password is None:
            raise RuntimeError("Tenant provisioning database configuration is incomplete")

    def _build_connection_url(self, database: str, *, drivername: str = "postgresql+asyncpg") -> URL:
        return self._endpoint.url_for(database, drivername=drivername)

    def _get_tenant_connection_string(self, tenant: str) -> str:
        """Get connection string for a specific tenant database."""
        tenant = validate_tenant_name(tenant)
        return self._build_connection_url(tenant).render_as_string(hide_password=False)

    async def _connect_admin_database(self) -> psycopg.AsyncConnection:
        """Open an autocommit admin connection for database-level DDL."""
        if self._on_maintenance_connect is not None:
            self._on_maintenance_connect()
        return await self._admin_psycopg_async_connect(
            host=self.host,
            port=self.port,
            user=self.username,
            password=self.password,
            dbname=self.admin_database,
            autocommit=True,
        )

    def _tenant_resource_name(self, tenant: str) -> str:
        tenant = validate_tenant_name(tenant)
        protected = excluded_tenant_database_names(envvars.process_environment()) | {
            self.admin_database.strip().lower()
        }
        health_database = envvars.DB_HEALTHCHECK_DATABASE.get("").strip().lower()
        if health_database:
            protected.add(health_database)
        if tenant in protected:
            raise ValueError("Infrastructure databases cannot be tenant lifecycle targets")
        return tenant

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

    @asynccontextmanager
    async def provisioning_session(self, tenant: str) -> AsyncIterator[psycopg.AsyncConnection]:
        """Yield a maintenance-database connection holding the tenant's provisioning lock."""
        connection = await self._connect_admin_database()
        try:
            async with provisioning_lock(connection, tenant):
                yield connection
        finally:
            await connection.close()

    @asynccontextmanager
    async def catalog_session(self, tenant: str) -> AsyncIterator[psycopg.AsyncConnection]:
        """Yield an autocommit connection to the tenant's own database for catalog writes."""
        # Advisory locks are database-scoped. Every catalog writer, including model defaults and registration,
        # must acquire its transaction lock in the tenant database rather than the maintenance database.
        tenant = self._tenant_resource_name(tenant)
        connection = await self._admin_psycopg_async_connect(
            self._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False),
            autocommit=True,
        )
        try:
            if connection.info.dbname != tenant:
                raise RuntimeError("Tenant catalog connection targets a different database")
            yield connection
        finally:
            await connection.close()

    async def provisioning_status(self, tenant: str) -> tuple[bool, bool]:
        """Distinguish an allocated database from a completed, migrated tenant."""

        tenant = validate_tenant_name(tenant)
        connection = await self._connect_admin_database()
        try:
            settings = await catalog_settings(connection, tenant)
        finally:
            await connection.close()
        if settings is None:
            return False, False
        receipt = read_receipt(settings)
        from framework.database.tenant_provisioning_jobs import (  # noqa: PLC0415  # LAYER-1: database.tenant_provisioning_jobs imports TenantProvisioner from this module
            operation,
        )

        queued_operation = operation(receipt)
        if queued_operation is not None and queued_operation["status"] != "completed":
            return True, False
        if settings.membership is None or (
            receipt is not None and (receipt["phase"] != "complete" or receipt["model_defaults_pending"])
        ):
            return True, False
        return True, current_lineages(build_migration_plan(), settings.membership.heads)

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

        # Alembic uses a sync driver, so swap drivername via URL.set rather
        # than string-replacing the scheme prefix on the asyncpg DSN.
        sync_url = self._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)

        env = dict(envvars.process_environment())
        env["DATABASE_URL"] = sync_url

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "scripts/db_migrate.py",
            "--migrations-only",
            cwd=_AGENTFLOW_DIR,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await _communicate_migration(proc)
        except SubprocessOutputLimitError as exc:
            logger.error(
                f"Migration plan for tenant '{tenant}' exceeded its output limit and was killed",
                event="tenant.provisioning.migration_output_exceeded",
                data={"tenant": tenant, "pipe": exc.pipe, "max_bytes": exc.max_bytes},
            )
            raise RuntimeError(
                f"Migration failed: migration {exc.pipe} exceeded {exc.max_bytes} bytes and the process was killed"
            ) from exc
        except asyncio.CancelledError:

            async def drain_migration() -> None:
                # Over the cap the child is already killed and reaped, which is all a stop needs.
                with suppress(SubprocessOutputLimitError):
                    await _communicate_migration(proc)

            async def stop_migration() -> None:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                try:
                    await asyncio.wait_for(drain_migration(), timeout=5)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await drain_migration()

            await await_cancellation_safe(stop_migration())
            raise
        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            logger.error(
                f"Migration plan failed for tenant '{tenant}': {redact_text(stderr)}",
                event="tenant.provision.migration_failed",
            )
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
            from framework.bootstrap.tenant_bootstrap import (  # noqa: PLC0415  # LAYER-1: bootstrap.tenant_bootstrap loads the runtime, which imports framework.database
                bootstrap_tenant,
            )
            from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: database.connection composes PostgreSQLDatabase, which imports this module
                get_database,
            )

            async with tenant_context(tenant):
                db = await get_database()

                logger.info(f"Bootstrapping system data for tenant '{tenant}'...")
                result = await bootstrap_tenant(db)

                logger.info(
                    f"Bootstrap result for '{tenant}': {result.agents_upserted} agents, "
                    f"{result.relationships_synced} relationships, {result.kbs_synced} KBs"
                )

        except ImportError as e:
            logger.warning(
                "Bootstrap module not available for tenant",
                event="tenant.provision.bootstrap_unavailable",
                data={"tenant": tenant, **exception_log_data(e)},
            )
            raise

    async def initialize_model_defaults(self, tenant: str, *, provisioning_receipt: dict | None = None) -> None:
        """Save current model defaults for a database with a verified creation receipt: the enabled model selection and
        the workspace default image model it implies.

        Historical migrations retain their original model snapshots. Call this
        only after migrating a newly created database. The defaults and clearing
        the pending intent commit together so retries preserve later saved choices.
        """

        tenant = validate_tenant_name(tenant)
        load_configured_extensions()
        enabled_models = get_default_enabled_model_ids()
        # The workspace default image model is the first image model, in catalog order, that the defaults enable.
        default_image_generation_model = next(
            (model for model in get_image_generation_model_ids() if model in enabled_models), None
        )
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
                    SET llm_enabled_models = $1::jsonb, default_image_generation_model = $2, updated_at = NOW()
                    WHERE id = '00000000-0000-0000-0000-000000000001'
                    RETURNING id
                    """,
                    json.dumps(enabled_models),
                    default_image_generation_model,
                )
                if row_id is None:
                    raise RuntimeError("Tenant configuration row is missing after migrations.")
                if provisioning_receipt is not None:
                    completed = {**provisioning_receipt, "model_defaults_pending": False}
                    await connection.execute("SELECT pg_advisory_xact_lock($1)", catalog_lock_key(tenant))
                    # allow[QRY-5/formatted-sql:module-constant]: literal CATALOG_QUERY constant; datname binds
                    row = await connection.fetchrow(CATALOG_QUERY + " AND d.datname = $1", tenant)
                    if row is None:
                        raise RuntimeError("Tenant provisioning database is not available")
                    catalog = read_catalog(*row)
                    await connection.execute(comment_statement(replace(catalog, provisioning=completed)).as_string())
        finally:
            await connection.close()

    async def provision_s3_bucket(self, tenant: str) -> tuple[str, bool]:
        """Provision the tenant-scoped S3 bucket used by AgentFlow file storage."""
        tenant = validate_tenant_name(tenant)

        s3_service = get_s3_service(tenant)
        bucket_created = await s3_service.ensure_bucket_provisioned()
        return s3_service.bucket_name, bucket_created

    async def deprovision_s3_bucket(self, tenant: str) -> tuple[str, bool]:
        """Permanently delete the tenant-scoped S3 bucket and its contents."""
        tenant = validate_tenant_name(tenant)

        s3_service = get_s3_service(tenant)
        bucket_deleted = await s3_service.delete_bucket_and_all_objects()
        return s3_service.bucket_name, bucket_deleted

    async def provision_tenant(
        self,
        tenant: str,
        run_migrations: bool = True,
        seed_data: bool = True,
        provision_s3_bucket: bool = True,
        *,
        operation_id: str | None = None,
    ) -> dict:
        """
        Full tenant provisioning workflow.

        1. Create PostgreSQL database and record durable intent
        2. Provision tenant S3 bucket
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
        tenant = self._tenant_resource_name(tenant)
        result = {
            "tenant": tenant,
            "database_created": False,
            "migrations_run": False,
            "data_seeded": False,
            "s3_bucket": None,
            "s3_bucket_created": False,
            "errors": [],
        }

        from framework.database.tenant_provisioning_jobs import (  # noqa: PLC0415  # LAYER-1: database.tenant_provisioning_jobs imports TenantProvisioner from this module
            operation,
        )

        async with self.provisioning_session(tenant) as maintenance:
            # A discovered operation may have been removed before this worker acquired the lock.
            if operation_id is None:
                result["database_created"] = await self.create_database(tenant)
            settings = await catalog_settings(maintenance, tenant)
            if operation_id is not None and settings is None:
                raise ProvisioningBusy("Provisioning operation was removed or superseded")
            async with self.catalog_session(tenant) as connection:
                receipt = read_receipt(settings)
                if receipt is None:
                    receipt = {"version": 1, "model_defaults_pending": result["database_created"]}
                queued_operation = operation(receipt)
                if operation_id is None:
                    if queued_operation is not None and queued_operation["status"] in {"queued", "running"}:
                        raise ProvisioningBusy("A queued provisioning operation owns this tenant")
                    receipt.pop("operation", None)  # An explicit legacy rerun supersedes the current ticket.
                    queued_operation = None
                else:
                    if queued_operation is None or queued_operation["id"] != operation_id:
                        raise ProvisioningBusy("Provisioning operation was superseded")
                    if queued_operation["status"] == "completed":
                        return queued_operation["result"]
                    if queued_operation["status"] == "failed":
                        raise ProvisioningBusy("Failed provisioning requires explicit operator retry")
                    options = {
                        "run_migrations": run_migrations,
                        "seed_data": seed_data,
                        "provision_s3_bucket": provision_s3_bucket,
                    }
                    if queued_operation["options"] != options:
                        raise ProvisioningBusy("Provisioning operation options changed")
                    queued_operation["status"] = "running"
                    queued_operation["attempts"] = queued_operation.get("attempts", 0) + 1
                    result["database_created"] = queued_operation["database_created"]
                try:

                    async def phase(name: str) -> None:
                        receipt["phase"] = name
                        await write_receipt(connection, tenant, receipt)

                    # Record intent before storage effects, and keep the last attempted stage on failure.
                    await phase("storage")
                    if provision_s3_bucket:
                        result["s3_bucket"], result["s3_bucket_created"] = await self.provision_s3_bucket(tenant)

                    if run_migrations:
                        await phase("migrations")
                        await self.run_migrations(tenant)
                        result["migrations_run"] = True
                        if receipt["model_defaults_pending"]:
                            await phase("model_defaults")
                            await self.initialize_model_defaults(tenant, provisioning_receipt=receipt)
                            receipt["model_defaults_pending"] = False

                    if seed_data and result["migrations_run"]:
                        await phase("bootstrap")
                        await self.seed_default_data(tenant)
                        result["data_seeded"] = True

                    if result["migrations_run"]:
                        await phase("registration")
                        await asyncio.to_thread(
                            register_migrated_tenant,
                            tenant,
                            database_url=self._build_connection_url(tenant, drivername="postgresql").render_as_string(
                                hide_password=False
                            ),
                        )
                    if queued_operation is not None:
                        queued_operation.update(status="completed", result=result)
                        queued_operation.pop("error_code", None)
                    await phase("complete")
                except BaseException as error:
                    if queued_operation is not None:
                        queued_operation["status"] = "queued" if isinstance(error, asyncio.CancelledError) else "failed"
                        queued_operation["error_code"] = f"provisioning_interrupted:{type(error).__name__}"
                        await await_cancellation_safe(write_receipt(connection, tenant, receipt))
                    raise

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
        tenant = self._tenant_resource_name(tenant)
        async with self.provisioning_session(tenant):
            database_exists = await self.database_exists(tenant)
            s3_bucket = None
            s3_bucket_deleted = False
            if deprovision_s3_bucket:
                s3_bucket, s3_bucket_deleted = await self.deprovision_s3_bucket(tenant)

            if not database_exists:
                logger.warning(
                    f"Database for tenant '{tenant}' does not exist", event="tenant.deprovision.database_missing"
                )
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

                # WITH (FORCE) also ends a backend that is still exiting after the terminate above, which would
                # otherwise fail the drop with ObjectInUse (PostgreSQL 13+).
                drop_statement = "DROP DATABASE {} WITH (FORCE)" if force else "DROP DATABASE {}"
                drop_database_sql = sql.SQL(drop_statement).format(sql.Identifier(tenant))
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
