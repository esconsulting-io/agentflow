"""Migration evidence for single databases and installations with a tenant fleet."""

import json
import os
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import dialect

from framework.database.errors import TenantSchemaNotReady
from framework.extensions.migrations import MigrationPlan, build_migration_plan
from framework.logging.enhanced_logger import get_logger
from framework.tenant_discovery import TENANT_LIST_ENV_VARS, resolve_business_tenants

logger = get_logger()
_HEADS_SETTING = "agentflow.migration_heads="
_QUOTE = dialect().identifier_preparer.quote_identifier


def uses_fleet_readiness() -> bool:
    from config.settings import production_like_environment

    return not os.environ.get("TENANT", "").strip() and (
        any(os.environ.get(key) for key in (*TENANT_LIST_ENV_VARS, "DB_HEALTHCHECK_DATABASE"))
        or production_like_environment()
    )


def lineage_query(plan: MigrationPlan) -> str:
    # MigrationTarget validates each extension's schema against its deterministic identifier.
    return " UNION ALL ".join(
        f"SELECT {index} AS target_index, version_num FROM "
        f"{_QUOTE(target.version_table_schema or 'public')}.{_QUOTE('alembic_version')}"
        for index, target in enumerate(plan.targets)
    )


def current_lineages(plan: MigrationPlan, applied: dict[str, Any]) -> bool:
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
    explicit = any(env.get(key, "").strip() for key in TENANT_LIST_ENV_VARS)
    roster = resolve_business_tenants(env) if explicit else []
    rows = (
        await session.execute(
            sa.text("""
        SELECT d.datname, s.setconfig FROM pg_catalog.pg_database d
        JOIN pg_catalog.pg_db_role_setting s ON s.setdatabase=d.oid AND s.setrole=0
        WHERE NOT d.datistemplate AND d.datallowconn AND ('agentflow.tenant=' || d.datname)=ANY(s.setconfig)
          AND (NOT :explicit OR d.datname=ANY(CAST(:roster AS text[])))
    """),
            {"explicit": explicit, "roster": roster},
        )
    ).all()
    if not explicit:
        # Reuse exactly the workload discovery exclusions, including the readiness database.
        from framework.tenant_discovery import excluded_tenant_database_names

        excluded = excluded_tenant_database_names(env) | {env.get("DB_HEALTHCHECK_DATABASE", "").strip().lower()}
        rows = [(name, config) for name, config in rows if name not in excluded]
    if not rows or (explicit and set(roster) != {name for name, _settings in rows}):
        return False
    for _name, settings in rows:
        receipt = next((s.removeprefix(_HEADS_SETTING) for s in settings if s.startswith(_HEADS_SETTING)), None)
        if receipt is None:
            return False
        try:
            heads = json.loads(receipt)
        except ValueError:
            return False
        if not isinstance(heads, dict) or not current_lineages(plan, heads):
            return False
    return True


async def require_tenant_schema(database: Any) -> None:
    """Check the selected database once before publishing its pool to fleet workers."""
    if not uses_fleet_readiness():
        return
    try:
        async with database.async_session_factory() as session:
            if await database_migrations_current(session, build_migration_plan()):
                return
    except sa.exc.ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"42P01", "3F000"}:
            raise
        raise TenantSchemaNotReady("Tenant migration lineage is missing") from exc
    raise TenantSchemaNotReady("Tenant migration is pending")
