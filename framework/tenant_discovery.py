"""Tenant database discovery helpers shared by migrations and workers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
import os
import re
from typing import Any
from urllib.parse import quote_plus, unquote, urlparse, urlunparse

from framework.logging.enhanced_logger import get_logger

TENANT_LIST_ENV_VARS = ("TENANT_NAMES", "TENANT_DATABASES")
DEFAULT_ADMIN_DATABASE = "postgres"
DEFAULT_EXCLUDED_DATABASES = frozenset({"postgres", "template0", "template1", "rdsadmin"})
TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# Callable that opens a psycopg-style connection context manager to an admin
# database. Tests can inject a fake without importing psycopg.
AdminConnector = Callable[[str], AbstractContextManager[Any]]

logger = get_logger()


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


def _control_database_name(env: Mapping[str, str]) -> str | None:
    raw_url = env.get("AGENTFLOW_CONTROL_DATABASE_URL", "").strip()
    if not raw_url:
        retired_name = env.get("AGENTFLOW_CONTROL_DATABASE_NAME", "").strip()
        return normalize_tenant_name(retired_name) if retired_name else None
    parsed = urlparse(raw_url)
    database_name = unquote(parsed.path.removeprefix("/")).strip().lower()
    if not parsed.scheme or not database_name or "/" in database_name:
        raise ValueError("AGENTFLOW_CONTROL_DATABASE_URL must identify exactly one PostgreSQL database")
    return database_name


def reject_control_database_tenants(tenants: Iterable[str], env: Mapping[str, str]) -> None:
    """Fail when an explicit or derived tenant targets installation control data."""
    control_database = _control_database_name(env)
    retired = set(parse_tenant_list(env.get("AGENTFLOW_RETIRED_DATABASE_NAMES", "agentflow_control")))
    if control_database is not None:
        retired.add(control_database)
    selected_tenants = {normalize_tenant_name(tenant) for tenant in tenants}
    if retired & selected_tenants:
        raise ValueError("Retired control database cannot be configured as a tenant database")


def _excluded_database_names(env: Mapping[str, str]) -> set[str]:
    excluded = set(DEFAULT_EXCLUDED_DATABASES)
    excluded.update(parse_tenant_list(env.get("AGENTFLOW_RETIRED_DATABASE_NAMES", "agentflow_control")))
    for env_var in ("POSTGRES_ADMIN_DB",):
        database_name = env.get(env_var, "").strip().lower()
        if database_name:
            excluded.add(database_name)
    raw_extra = env.get("TENANT_DATABASES_EXCLUDE", "").strip()
    if raw_extra:
        excluded.update(parse_tenant_list(raw_extra))
    control_database = _control_database_name(env)
    if control_database is not None:
        excluded.add(control_database)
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
            logger.debug(
                "Skipping non-tenant database name during discovery",
                event="tenant_database_discovery_invalid_name",
                data={"database_name": database_name},
            )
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
        reject_control_database_tenants([tenant], env_map)
        logger.info("Using TENANT override", event="tenant_discovery_override", data={"tenant": tenant})
        return [tenant]

    for env_var in TENANT_LIST_ENV_VARS:
        raw_tenant_list = env_map.get(env_var, "").strip()
        if raw_tenant_list:
            tenants = parse_tenant_list(raw_tenant_list)
            reject_control_database_tenants(tenants, env_map)
            logger.info(
                "Using explicit tenant list",
                event="tenant_discovery_explicit_list",
                data={"env_var": env_var, "tenant_count": len(tenants)},
            )
            return tenants

    discover = tenant_discoverer or discover_tenants_from_postgres
    tenants = discover(env_map)
    reject_control_database_tenants(tenants, env_map)
    logger.info(
        "Discovered tenant databases from PostgreSQL",
        event="tenant_database_discovery_complete",
        data={"tenant_count": len(tenants)},
    )
    return tenants


def resolve_business_tenants(
    env: Mapping[str, str] | None = None,
    tenant_discoverer: Callable[[Mapping[str, str]], list[str]] | None = None,
) -> list[str]:
    """Resolve tenant databases that are eligible for business workloads.

    The readiness database is infrastructure-owned and may intentionally have a
    tenant-shaped name. Keep it available to migration tooling while excluding
    it from scheduled, outbox, and Slack worker execution.
    """
    env_map = env or os.environ
    tenants = resolve_tenants(env=env_map, tenant_discoverer=tenant_discoverer)
    healthcheck_database = env_map.get("DB_HEALTHCHECK_DATABASE", "").strip().lower()
    if not healthcheck_database:
        return tenants

    business_tenants = [tenant for tenant in tenants if tenant != healthcheck_database]
    if len(business_tenants) != len(tenants):
        logger.debug(
            "Excluded readiness database from business tenant discovery",
            event="business_tenant_discovery_healthcheck_excluded",
            data={"database_name": healthcheck_database},
        )
    return business_tenants


def build_admin_database_url(env: Mapping[str, str] | None = None) -> str:
    """
    Build a DATABASE_URL pointing at the PostgreSQL admin database.

    Used by ensure_tenant_database to connect as an admin user and create
    per-tenant databases on demand. The connection reuses the same host and
    credentials as tenant connections; only the database name changes. Override
    the admin DB name with POSTGRES_ADMIN_DB (defaults to postgres).
    """
    env_map = env or os.environ
    admin_db = env_map.get("POSTGRES_ADMIN_DB", DEFAULT_ADMIN_DATABASE).strip() or DEFAULT_ADMIN_DATABASE
    return build_tenant_database_url(admin_db, env=env_map)


def _default_admin_connector(url: str) -> AbstractContextManager[Any]:
    """Default psycopg connector used by tenant database discovery and creation."""
    import psycopg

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
    Raises on connection or permission errors so the caller can mark the tenant
    as failed.
    """
    tenant = normalize_tenant_name(tenant)
    reject_control_database_tenants([tenant], env or os.environ)
    admin_url = build_admin_database_url(env=env)
    open_connection = connector or _default_admin_connector

    with open_connection(admin_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (tenant,))
        if cur.fetchone() is not None:
            logger.info("Database already exists for tenant", event="tenant_database_exists", data={"tenant": tenant})
            return False

        # normalize_tenant_name restricts characters to [a-z0-9_-], so the
        # double-quoted identifier below cannot contain a closing quote.
        cur.execute(f'CREATE DATABASE "{tenant}"')
        logger.info("Created database for tenant", event="tenant_database_created", data={"tenant": tenant})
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
