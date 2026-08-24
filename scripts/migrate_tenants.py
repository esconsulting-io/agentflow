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
import logging
import os
from pathlib import Path
import subprocess
import sys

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
    ensure_tenant_database as ensure_tenant_database,
    normalize_tenant_name as normalize_tenant_name,
    parse_tenant_list as parse_tenant_list,
    reject_control_database_tenants as reject_control_database_tenants,
    resolve_business_tenants as resolve_business_tenants,
    resolve_tenants as resolve_tenants,
)

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def run_model_catalog_migration(
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Apply the configured global catalog lineage once per rollout."""
    child_env = dict(os.environ if env is None else env)
    if not child_env.get("AGENTFLOW_CONTROL_DATABASE_URL", "").strip():
        logger.info("AGENTFLOW_CONTROL_DATABASE_URL is not configured; skipping installation-control migration")
        return True
    if not child_env.get("AGENTFLOW_INSTALLATION_ID", "").strip():
        logger.error("AGENTFLOW_INSTALLATION_ID is required when AGENTFLOW_CONTROL_DATABASE_URL is configured")
        return False
    if child_env.get("SKIP_MIGRATIONS", "").lower() == "true":
        logger.info("SKIP_MIGRATIONS=true, skipping global model-catalog migration")
        return True

    logger.info("Running global model-catalog migration")
    run = runner or subprocess.run
    result = run(
        [sys.executable, "scripts/migrate_model_catalog.py"],
        cwd=str(PROJECT_ROOT),
        env=child_env,
        check=False,
        text=True,
    )
    if result.returncode == 0:
        logger.info("Global model-catalog migration succeeded")
        return True
    logger.error("Global model-catalog migration failed (exit_code=%s)", result.returncode)
    return False


def run_tenant_migration(
    tenant: str,
    env: Mapping[str, str] | None = None,
    database_ensurer: Callable[[str, Mapping[str, str]], bool] | None = None,
) -> bool:
    """Run db_migrate.py for a single tenant, creating the database if missing."""
    tenant = normalize_tenant_name(tenant)
    child_env = dict(env or os.environ)
    reject_control_database_tenants([tenant], child_env)
    child_env["TENANT"] = tenant
    child_env["DATABASE_URL"] = build_tenant_database_url(tenant, env=child_env)

    # Ensure the tenant database exists before Alembic tries to connect.
    # Alembic has no "create if missing" mode; without this step a brand new
    # tenant would fail with a "database does not exist" error on first deploy.
    # Opt out via SKIP_ENSURE_DATABASE=true if provisioning is handled elsewhere.
    if child_env.get("SKIP_ENSURE_DATABASE", "").lower() != "true":
        ensure = database_ensurer or (lambda t, e: ensure_tenant_database(t, env=e))
        try:
            ensure(tenant, child_env)
        except Exception as exc:
            logger.error("Failed to ensure database exists for tenant '%s': %s", tenant, exc, exc_info=True)
            return False

    logger.info("Running migration for tenant: %s", tenant)
    result = subprocess.run(
        [sys.executable, "scripts/db_migrate.py"],
        cwd=str(PROJECT_ROOT),
        env=child_env,
        check=False,
    )
    success = result.returncode == 0
    if success:
        logger.info("Tenant migration succeeded: %s", tenant)
    else:
        logger.error("Tenant migration failed: %s (exit_code=%s)", tenant, result.returncode)
    return success


def run_all_tenant_migrations(
    tenants: Sequence[str],
    runner: Callable[[str], bool] | None = None,
) -> tuple[list[str], list[str]]:
    """Run migrations across tenants and return (succeeded, failed)."""
    run_tenant = runner or run_tenant_migration
    succeeded: list[str] = []
    failed: list[str] = []

    for tenant in tenants:
        if run_tenant(tenant):
            succeeded.append(tenant)
        else:
            failed.append(tenant)

    return succeeded, failed


def main() -> int:
    """Entry point for tenant-aware migration orchestration."""
    logger.info("=" * 60)
    logger.info("AgentFlow Tenant Migration Orchestrator")
    logger.info("=" * 60)

    if not run_model_catalog_migration():
        return 1

    try:
        tenants = resolve_tenants()
    except Exception as exc:
        logger.error("Failed to resolve tenants: %s", exc, exc_info=True)
        return 1

    if not tenants:
        logger.warning("No tenants resolved. Nothing to migrate.")
        return 0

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
