"""Migration evidence for single databases and installations with a tenant fleet."""

import asyncio
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.exc import ProgrammingError

from config import environment as envvars
from config.settings import production_like_environment
from framework.database.errors import TenantSchemaNotReady
from framework.database.tenant_catalog import CATALOG_QUERY, TenantCatalogError, read_catalog
from framework.extensions.migrations import MigrationPlan, build_migration_plan
from framework.extensions.tenant_discovery import TENANT_DISCOVERY_PROVIDER_ENV
from framework.logging.enhanced_logger import get_logger
from framework.tenant_discovery import TENANT_LIST_ENV_VARS, excluded_tenant_database_names, resolve_business_tenants
from framework.utils.db_session import session_scope

logger = get_logger()
_QUOTE = dialect().identifier_preparer.quote_identifier


def uses_fleet_readiness() -> bool:

    return not envvars.TENANT.get("").strip() and (
        any(
            envvars.read_env(key)
            for key in (*TENANT_LIST_ENV_VARS, "DB_HEALTHCHECK_DATABASE", TENANT_DISCOVERY_PROVIDER_ENV)
        )
        or production_like_environment()
    )


def lineage_query(plan: MigrationPlan) -> str:
    # MigrationTarget validates each extension's schema against its deterministic identifier.
    return " UNION ALL ".join(
        f"SELECT {index} AS target_index, version_num FROM "  # noqa: S608  # QRY-5[fixed-identifier]: int index and quoted, validated schema identifiers
        f"{_QUOTE(target.version_table_schema or 'public')}.{_QUOTE('alembic_version')}"
        for index, target in enumerate(plan.targets)
    )


def current_lineages(plan: MigrationPlan, applied: Mapping[str, object]) -> bool:
    for target in plan.targets:
        head = applied.get(target.target_id)
        if not isinstance(head, str) or not head or (head != target.head and head in target.known_revisions):
            logger.warning(
                "Applied migration heads do not match the running code",
                event="readiness.migrations_mismatch",
                data={"lineage": target.target_id, "required_head": target.head, "applied_head": head},
            )
            return False
    return True


async def database_migrations_current(session: Any, plan: MigrationPlan) -> bool:
    rows = (await session.execute(sa.text(lineage_query(plan)))).fetchall()
    applied: dict[str, str] = {}
    for index, version in ((row.target_index, row.version_num) for row in rows):
        lineage = plan.targets[index].target_id
        if lineage in applied:
            return False
        applied[lineage] = version
    return current_lineages(plan, applied)


async def fleet_migrations_current(session: Any, plan: MigrationPlan, env: dict[str, str]) -> bool:
    """One cluster-catalog read, including missing databases named by an explicit roster."""
    explicit = any(env.get(key, "").strip() for key in (*TENANT_LIST_ENV_VARS, TENANT_DISCOVERY_PROVIDER_ENV))
    roster = await asyncio.to_thread(resolve_business_tenants, env) if explicit else []
    rows = (
        await session.execute(
            # allow[QRY-5/formatted-sql:module-constant]: literal CATALOG_QUERY constant; datname binds
            sa.text(CATALOG_QUERY + " AND (NOT :explicit OR d.datname=ANY(CAST(:roster AS text[])))"),
            {"explicit": explicit, "roster": roster},
        )
    ).all()
    if not explicit:
        # Reuse exactly the workload discovery exclusions, including the readiness database.

        excluded = excluded_tenant_database_names(env) | {env.get("DB_HEALTHCHECK_DATABASE", "").strip().lower()}
        rows = [(name, config, comment) for name, config, comment in rows if name not in excluded]
    try:
        members = [read_catalog(name, settings, comment).membership for name, settings, comment in rows]
    except TenantCatalogError:
        return False
    present = {member.tenant for member in members if member is not None}
    if not present or (explicit and set(roster) != present):
        return False
    return all(current_lineages(plan, member.heads) for member in members if member is not None)


async def require_tenant_schema(database: Any) -> None:
    """Check the selected database once before publishing its pool to fleet workers."""
    if not uses_fleet_readiness():
        return
    try:
        async with session_scope(database, None) as session:
            if await database_migrations_current(session, build_migration_plan()):
                return
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"42P01", "3F000"}:
            raise
        raise TenantSchemaNotReady("Tenant migration lineage is missing") from exc
    raise TenantSchemaNotReady("Tenant migration is pending")
