"""Tenant database discovery helpers shared by migrations and workers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
import os
import re
from typing import Any, LiteralString, cast
from urllib.parse import unquote, urlparse

import psycopg

from framework.database.tenant_catalog import (
    CATALOG_QUERY,
    catalog_lock_key,
    comment_statement,
    read_catalog,
    with_membership,
)
from framework.database_endpoint import (
    DatabaseEndpoint,
    validate_tenant_name as normalize_tenant_name,
)
from framework.extensions import migrations
from framework.extensions.tenant_discovery import TENANT_DISCOVERY_PROVIDER_ENV, discover_extension_tenants
from framework.logging.enhanced_logger import get_logger

TENANT_LIST_ENV_VARS = ("TENANT_NAMES", "TENANT_DATABASES")
DEFAULT_ADMIN_DATABASE = "postgres"
DEFAULT_EXCLUDED_DATABASES = frozenset({"postgres", "template0", "template1", "rdsadmin"})

# Callable that opens a psycopg-style connection context manager to an admin
# database. Tests can inject a fake without importing psycopg.
AdminConnector = Callable[[str], AbstractContextManager[Any]]

logger = get_logger()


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


def excluded_tenant_database_names(env: Mapping[str, str]) -> set[str]:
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
    env_map = os.environ if env is None else env
    admin_url = build_admin_database_url(env=env_map)
    open_connection = connector or _default_admin_connector
    excluded = excluded_tenant_database_names(env_map)

    with open_connection(admin_url) as conn, conn.cursor() as cur:
        # allow[QRY-5/formatted-sql:module-constant]: CATALOG_QUERY is a literal tenant_catalog constant
        cur.execute(CATALOG_QUERY + " ORDER BY d.datname")
        rows = cur.fetchall()

    tenants: list[str] = []
    for database_name, settings, comment in rows:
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
        if tenant not in excluded and read_catalog(tenant, settings, comment).membership is not None:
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
    - Installation extension provider (exclusive with explicit lists)
    - TENANT_NAMES or TENANT_DATABASES
    - PostgreSQL database discovery
    """
    env_map = os.environ if env is None else env

    tenant_override = env_map.get("TENANT", "").strip()
    if tenant_override:
        tenant = normalize_tenant_name(tenant_override)
        reject_control_database_tenants([tenant], env_map)
        logger.info("Using TENANT override", event="tenant_discovery_override", data={"tenant": tenant})
        return [tenant]

    if env_map.get(TENANT_DISCOVERY_PROVIDER_ENV):
        if any(env_map.get(name, "").strip() for name in TENANT_LIST_ENV_VARS):
            raise ValueError("Tenant discovery provider cannot be combined with TENANT_NAMES or TENANT_DATABASES")
        tenants = discover_extension_tenants(env_map)
        assert tenants is not None
        if len(tenants) != len(set(tenants)) or any(normalize_tenant_name(tenant) != tenant for tenant in tenants):
            raise ValueError("Tenant discovery provider must return unique exact tenant names")
        reject_control_database_tenants(tenants, env_map)
        if set(tenants) & excluded_tenant_database_names(env_map):
            raise ValueError("Tenant discovery provider returned an infrastructure database")
        return tenants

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
    env_map = os.environ if env is None else env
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

    Read cluster membership using the configured endpoint and POSTGRES_ADMIN_DB.
    """
    env_map = os.environ if env is None else env
    admin_db = env_map.get("POSTGRES_ADMIN_DB", DEFAULT_ADMIN_DATABASE).strip() or DEFAULT_ADMIN_DATABASE
    return build_tenant_database_url(admin_db, env=env_map)


def _default_admin_connector(url: str) -> AbstractContextManager[Any]:
    """Open the catalog reader on the configured PostgreSQL endpoint."""
    return psycopg.connect(url, autocommit=True)


def register_migrated_tenant(
    tenant: str, env: Mapping[str, str] | None = None, *, database_url: str | None = None
) -> None:
    """Publish membership after explicit provisioning or adoption of a migrated database."""
    from framework.database.schema_readiness import (  # noqa: PLC0415  # LAYER-1: cycle via framework.database.schema_readiness
        lineage_query,
    )

    tenant = normalize_tenant_name(tenant)
    env_map = os.environ if env is None else env
    if tenant in excluded_tenant_database_names(env_map):
        raise ValueError(f"Cannot register infrastructure database {tenant!r} as a tenant")
    with psycopg.connect(database_url or build_tenant_database_url(tenant, env_map)) as conn:
        if conn.info.dbname != tenant:
            raise RuntimeError("Tenant registration connection targets a different database")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (catalog_lock_key(tenant),))
        # allow[QRY-5/formatted-sql:module-constant]: literal CATALOG_QUERY constant; datname binds
        record = conn.execute(CATALOG_QUERY + " AND d.datname = %s", (tenant,)).fetchone()
        if record is None:
            raise RuntimeError("Tenant registration database is not available")
        catalog = read_catalog(*record)
        plan = migrations.build_migration_plan()
        expected = {index: target.head for index, target in enumerate(plan.targets)}
        # psycopg types queries as LiteralString; lineage_query quotes its validated schema identifiers (QRY-5).
        rows = conn.execute(cast(LiteralString, lineage_query(plan))).fetchall()
        if len(rows) != len(expected) or dict(rows) != expected:
            raise RuntimeError(
                f"Database {tenant!r} requires the current Core and extension migrations before adoption"
            )
        heads = {target.target_id: target.head for target in plan.targets}
        conn.execute(comment_statement(with_membership(catalog, heads)))


def build_tenant_database_url(tenant: str, env: Mapping[str, str] | None = None) -> str:
    """
    Build a tenant-scoped DATABASE_URL where database name equals tenant slug.

    Priority:
    1. AURORA_* variables
    2. DATABASE_URL rewritten to tenant database path
    """
    tenant = normalize_tenant_name(tenant)
    return DatabaseEndpoint.from_env(env).url_for(tenant, drivername="postgresql").render_as_string(hide_password=False)
