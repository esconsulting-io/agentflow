#!/usr/bin/env python3
"""
Run AgentFlow database migrations for all tenants.

Tenant resolution order:
1. TENANT override (single tenant)
2. Explicit tenant list from TENANT_NAMES or TENANT_DATABASES
3. PostgreSQL database discovery from the admin database
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from urllib.parse import quote_plus, urlparse, urlunparse

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

TENANT_LIST_ENV_VARS = ("TENANT_NAMES", "TENANT_DATABASES")
DEFAULT_ADMIN_DATABASE = "postgres"
DEFAULT_EXCLUDED_DATABASES = frozenset({"postgres", "template0", "template1", "rdsadmin"})
TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# Callable that opens a psycopg-style connection context manager to an admin
# database. Exposed as a parameter on ensure_tenant_database so tests can
# inject a fake without importing psycopg.
AdminConnector = Callable[[str], AbstractContextManager[Any]]

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def normalize_tenant_name(tenant_name: str) -> str:
    """Normalize and validate tenant name for use as a PostgreSQL database name."""
    normalized = tenant_name.strip().lower()
    if not normalized:
        raise ValueError("Tenant name cannot be empty")
    if not TENANT_NAME_RE.match(normalized):
        raise ValueError(
            f"Invalid tenant name '{tenant_name}': must be 1-63 lowercase alphanumeric, hyphen, or underscore"
        )
    return normalized


def parse_tenant_list(raw_tenant_list: str) -> list[str]:
    """Parse a tenant list string supporting comma and whitespace delimiters."""
    tenants = [token for token in re.split(r"[,\s]+", raw_tenant_list.strip()) if token]
    return dedupe_tenants(normalize_tenant_name(tenant) for tenant in tenants)


def dedupe_tenants(tenants: Iterable[str]) -> list[str]:
    """Preserve order while removing duplicates."""
    seen: set[str] = set()
    unique: list[str] = []
    for tenant in tenants:
        if tenant in seen:
            continue
        seen.add(tenant)
        unique.append(tenant)
    return unique


def _excluded_database_names(env: Mapping[str, str]) -> set[str]:
    excluded = set(DEFAULT_EXCLUDED_DATABASES)
    for env_var in ("POSTGRES_ADMIN_DB", "DB_HEALTHCHECK_DATABASE"):
        database_name = env.get(env_var, "").strip().lower()
        if database_name:
            excluded.add(database_name)
    raw_extra = env.get("TENANT_DATABASES_EXCLUDE", "").strip()
    if raw_extra:
        excluded.update(parse_tenant_list(raw_extra))
    return excluded


def discover_tenants_from_postgres(
    env: Mapping[str, str] | None = None,
    connector: AdminConnector | None = None,
) -> list[str]:
    """Discover tenant databases from PostgreSQL without relying on an external tenant registry."""
    env_map = env or os.environ
    admin_url = build_admin_database_url(env=env_map)
    open_connection = connector or _default_admin_connector
    excluded = _excluded_database_names(env_map)

    with open_connection(admin_url) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT datname
            FROM pg_database
            WHERE datistemplate = false
              AND datallowconn = true
            ORDER BY datname
            """
        )
        rows = cur.fetchall()

    tenants: list[str] = []
    for row in rows:
        database_name = row[0] if isinstance(row, tuple) and row else row
        if not isinstance(database_name, str):
            continue
        candidate = database_name.strip().lower()
        if candidate in excluded:
            continue
        try:
            tenant = normalize_tenant_name(database_name)
        except ValueError:
            logger.debug("Skipping non-tenant database name during discovery: %s", database_name)
            continue
        if tenant not in excluded:
            tenants.append(tenant)

    return dedupe_tenants(tenants)


def resolve_tenants(
    env: Mapping[str, str] | None = None,
    tenant_discoverer: Callable[[Mapping[str, str]], list[str]] | None = None,
) -> list[str]:
    """
    Resolve tenant list using override/list/discovery precedence.

    Precedence:
    - TENANT
    - TENANT_NAMES or TENANT_DATABASES
    - PostgreSQL database discovery
    """
    env_map = env or os.environ

    tenant_override = env_map.get("TENANT", "").strip()
    if tenant_override:
        tenant = normalize_tenant_name(tenant_override)
        logger.info("Using TENANT override: %s", tenant)
        return [tenant]

    for env_var in TENANT_LIST_ENV_VARS:
        raw_tenant_list = env_map.get(env_var, "").strip()
        if raw_tenant_list:
            tenants = parse_tenant_list(raw_tenant_list)
            logger.info("Using explicit tenant list from %s (%d tenant(s))", env_var, len(tenants))
            return tenants

    discover = tenant_discoverer or discover_tenants_from_postgres
    tenants = discover(env_map)
    logger.info("Discovered %d tenant database(s) from PostgreSQL", len(tenants))
    return tenants


def build_admin_database_url(env: Mapping[str, str] | None = None) -> str:
    """
    Build a DATABASE_URL pointing at the PostgreSQL admin database.

    Used by ensure_tenant_database to connect as an admin user and create
    per-tenant databases on demand. The connection reuses the same host and
    credentials as tenant connections — the only thing that changes is the
    database name at the path. Override the admin DB name with
    POSTGRES_ADMIN_DB (defaults to 'postgres').
    """
    env_map = env or os.environ
    admin_db = env_map.get("POSTGRES_ADMIN_DB", DEFAULT_ADMIN_DATABASE).strip() or DEFAULT_ADMIN_DATABASE
    # Reuse the tenant URL builder: the admin DB name satisfies the same
    # identifier constraints (alphanumeric, underscore, hyphen).
    return build_tenant_database_url(admin_db, env=env_map)


def _default_admin_connector(url: str) -> AbstractContextManager[Any]:
    """Default psycopg connector used by ensure_tenant_database."""
    import psycopg  # Lazy import so unit tests with an injected connector don't pay for it.

    # CREATE DATABASE cannot run inside a transaction block, so autocommit is required.
    return psycopg.connect(url, autocommit=True)


def ensure_tenant_database(
    tenant: str,
    env: Mapping[str, str] | None = None,
    connector: AdminConnector | None = None,
) -> bool:
    """
    Ensure a PostgreSQL database exists for the tenant, creating it if missing.

    Returns True if the database was created, False if it already existed.
    Raises on connection or permission errors so the caller can mark the
    tenant as failed.

    Tenant names are validated via normalize_tenant_name before the CREATE
    DATABASE statement is built, so embedding the name inside a quoted
    identifier is safe (no injection surface).
    """
    tenant = normalize_tenant_name(tenant)
    admin_url = build_admin_database_url(env=env)
    open_connection = connector or _default_admin_connector

    with open_connection(admin_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (tenant,))
        if cur.fetchone() is not None:
            logger.info("Database already exists for tenant: %s", tenant)
            return False

        # normalize_tenant_name restricts characters to [a-z0-9_-], so the
        # double-quoted identifier below cannot contain a closing quote.
        cur.execute(f'CREATE DATABASE "{tenant}"')
        logger.info("Created database for tenant: %s", tenant)
        return True


def build_tenant_database_url(tenant: str, env: Mapping[str, str] | None = None) -> str:
    """
    Build a tenant-scoped DATABASE_URL where database name equals tenant slug.

    Priority:
    1. AURORA_* variables
    2. DATABASE_URL rewritten to tenant database path
    """
    env_map = env or os.environ
    tenant = normalize_tenant_name(tenant)

    host = env_map.get("AURORA_ENDPOINT")
    username = env_map.get("AURORA_USERNAME")
    password = env_map.get("AURORA_PASSWORD")
    port = env_map.get("AURORA_PORT", "5432")

    if host and username and password is not None:
        encoded_password = quote_plus(password)
        return f"postgresql://{username}:{encoded_password}@{host}:{port}/{tenant}"

    database_url = env_map.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "Database configuration missing. Set AURORA_ENDPOINT/AURORA_USERNAME/AURORA_PASSWORD or DATABASE_URL."
        )

    parsed = urlparse(database_url)
    if not parsed.scheme:
        raise RuntimeError(f"Invalid DATABASE_URL: {database_url}")
    return urlunparse(parsed._replace(path=f"/{tenant}"))


def run_tenant_migration(
    tenant: str,
    env: Mapping[str, str] | None = None,
    database_ensurer: Callable[[str, Mapping[str, str]], bool] | None = None,
) -> bool:
    """Run db_migrate.py for a single tenant, creating the database if missing."""
    tenant = normalize_tenant_name(tenant)
    child_env = dict(env or os.environ)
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
