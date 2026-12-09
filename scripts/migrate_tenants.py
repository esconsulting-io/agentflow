#!/usr/bin/env python3
"""
Run AgentFlow database migrations for all tenants.

Tenant resolution order:
1. TENANT override (single tenant)
2. Explicit tenant list from TENANT_NAMES or TENANT_DATABASES
3. PostgreSQL database discovery from the admin database
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Event

from dotenv import load_dotenv

from framework.tenant_discovery import (
    DEFAULT_ADMIN_DATABASE as DEFAULT_ADMIN_DATABASE,
    DEFAULT_EXCLUDED_DATABASES as DEFAULT_EXCLUDED_DATABASES,
    TENANT_LIST_ENV_VARS as TENANT_LIST_ENV_VARS,
    AdminConnector as AdminConnector,
    build_admin_database_url as build_admin_database_url,
    build_tenant_database_url as build_tenant_database_url,
    dedupe_tenants as dedupe_tenants,
    discover_tenants_from_postgres as discover_tenants_from_postgres,
    normalize_tenant_name as normalize_tenant_name,
    parse_tenant_list as parse_tenant_list,
    register_migrated_tenant,
    reject_control_database_tenants as reject_control_database_tenants,
    resolve_business_tenants as resolve_business_tenants,
    resolve_tenants as resolve_tenants,
)

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

MAX_PARALLEL_TENANT_MIGRATIONS = 2


def run_tenant_migration(
    tenant: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Upgrade an existing tenant database. Provisioning owns database creation."""
    tenant = normalize_tenant_name(tenant)
    child_env = dict(env or os.environ)
    reject_control_database_tenants([tenant], child_env)
    child_env["TENANT"] = tenant
    child_env["DATABASE_URL"] = build_tenant_database_url(tenant, env=child_env)

    logger.info("Running migration for tenant: %s", tenant)
    result = subprocess.run(
        [sys.executable, "scripts/db_migrate.py"],
        cwd=str(PROJECT_ROOT),
        env=child_env,
        check=False,
    )
    success = result.returncode == 0
    if success:
        try:
            register_migrated_tenant(tenant, child_env)
        except Exception:
            logger.exception("Migration completed but tenant registration failed for %s", tenant)
            return False
    if success:
        logger.info("Tenant migration succeeded: %s", tenant)
    else:
        logger.error("Tenant migration failed: %s (exit_code=%s)", tenant, result.returncode)
    return success


def run_all_tenant_migrations(
    tenants: Sequence[str],
    runner: Callable[[str], bool] | None = None,
    *,
    runner_raised: Event | None = None,
) -> tuple[list[str], list[str]]:
    """Run bounded tenant migrations and return input-ordered successes and failures.

    ``runner_raised`` is set when a runner raises; pass one in to observe that stop signal.
    """
    run_tenant = runner or run_tenant_migration
    succeeded: list[str] = []
    failed: list[str] = []

    if not tenants:
        return succeeded, failed

    # Tenant databases are isolated, but they share the same PostgreSQL server.
    # Limit concurrency to reduce wall time without opening one migration
    # connection per tenant at once.
    # Each worker starts the next tenant as soon as its previous one finishes. A runner exception
    # (not a failed migration) stops tenants that have not started yet and propagates.
    runner_raised = Event() if runner_raised is None else runner_raised

    def run_unless_stopped(tenant: str) -> bool | None:
        if runner_raised.is_set():
            return None
        try:
            return run_tenant(tenant)
        except BaseException:
            runner_raised.set()
            raise

    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_TENANT_MIGRATIONS, len(tenants))) as executor:
        for tenant, success in zip(tenants, executor.map(run_unless_stopped, tenants), strict=True):
            (succeeded if success else failed).append(tenant)

    return succeeded, failed


def main() -> int:
    """Entry point for tenant-aware migration orchestration."""
    logger.info("=" * 60)
    logger.info("AgentFlow Tenant Migration Orchestrator")
    logger.info("=" * 60)

    try:
        tenants = resolve_tenants()
    except Exception as exc:
        logger.error("Failed to resolve tenants: %s", exc, exc_info=True)
        return 1

    if not tenants:
        logger.error("No registered tenants. Set TENANT_NAMES to the verified roster for initial adoption.")
        return 1

    succeeded, failed = run_all_tenant_migrations(tenants)

    logger.info("=" * 60)
    logger.info("Tenant migration summary")
    logger.info("Total: %d | Succeeded: %d | Failed: %d", len(tenants), len(succeeded), len(failed))
    if failed:
        logger.error("Failed tenants: %s", ", ".join(failed))
        logger.info("=" * 60)
        return 1

    logger.info("All tenant migrations completed successfully")
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
