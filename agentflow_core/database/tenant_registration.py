"""Publish tenant catalog membership only for databases on the configured migration heads."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import LiteralString, cast

import psycopg

from agentflow_core.config import environment as envvars
from agentflow_core.database.lineage import lineage_query
from agentflow_core.database.migration_plan import build_migration_plan
from agentflow_core.database.tenant_catalog import (
    CATALOG_QUERY,
    catalog_lock_key,
    comment_statement,
    read_catalog,
    with_membership,
)
from agentflow_core.database.tenant_names import excluded_tenant_database_names
from agentflow_core.database_endpoint import validate_tenant_name as normalize_tenant_name


def register_migrated_tenant(
    tenant: str, env: Mapping[str, str] | None = None, *, database_url: str | Callable[[str], str]
) -> None:
    """Publish membership after explicit provisioning or adoption of a migrated database."""

    tenant = normalize_tenant_name(tenant)
    env_map = envvars.process_environment() if env is None else env
    if tenant in excluded_tenant_database_names(env_map):
        raise ValueError(f"Cannot register infrastructure database {tenant!r} as a tenant")
    url = database_url(tenant) if callable(database_url) else database_url
    with psycopg.connect(url) as conn:
        if conn.info.dbname != tenant:
            raise RuntimeError("Tenant registration connection targets a different database")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (catalog_lock_key(tenant),))
        # allow[QRY-5/formatted-sql:module-constant]: literal CATALOG_QUERY constant; datname binds
        record = conn.execute(CATALOG_QUERY + " AND d.datname = %s", (tenant,)).fetchone()
        if record is None:
            raise RuntimeError("Tenant registration database is not available")
        catalog = read_catalog(*record)
        plan = build_migration_plan()
        expected = {index: target.head for index, target in enumerate(plan.targets)}
        # psycopg types queries as LiteralString; lineage_query quotes its validated schema identifiers (QRY-5).
        rows = conn.execute(cast(LiteralString, lineage_query(plan))).fetchall()
        if len(rows) != len(expected) or dict(rows) != expected:
            raise RuntimeError(
                f"Database {tenant!r} requires the current Core and extension migrations before adoption"
            )
        heads = {target.target_id: target.head for target in plan.targets}
        conn.execute(comment_statement(with_membership(catalog, heads)))
