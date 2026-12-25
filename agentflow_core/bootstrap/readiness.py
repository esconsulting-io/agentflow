"""Select the installation roster before checking its migration evidence."""

import asyncio
from typing import Any

from agentflow_core.config import environment as envvars
from agentflow_core.database.connection import DATABASE_CONNECTIVITY_ERRORS, get_readiness_database
from agentflow_core.database.migration_plan import ExtensionMigrationError, MigrationPlan, build_migration_plan
from agentflow_core.database.schema_readiness import (
    database_migrations_current,
    fleet_lineages_current,
    uses_fleet_readiness,
)
from agentflow_core.extensions.tenant_discovery import TENANT_DISCOVERY_PROVIDER_ENV
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.tenant_discovery import (
    TENANT_LIST_ENV_VARS,
    excluded_tenant_database_names,
    resolve_business_tenants,
)
from agentflow_core.utils.db_session import session_scope

logger = get_logger()


async def fleet_migrations_current(session: Any, plan: MigrationPlan, env: dict[str, str]) -> bool:
    """One cluster-catalog read, including missing databases named by an explicit roster."""
    explicit = any(env.get(key, "").strip() for key in (*TENANT_LIST_ENV_VARS, TENANT_DISCOVERY_PROVIDER_ENV))
    if explicit:
        roster = await asyncio.to_thread(resolve_business_tenants, env)
        return await fleet_lineages_current(session, plan, roster, set())
    excluded = excluded_tenant_database_names(env) | {env.get("DB_HEALTHCHECK_DATABASE", "").strip().lower()}
    return await fleet_lineages_current(session, plan, None, excluded)


async def check_migrations_current() -> bool:
    """Return whether the database satisfies every migration required by this code.

    A revision known to this checkout but different from its head is behind or
    divergent and is not ready. An unknown applied revision is a newer head
    produced by a later deployment; accepting it keeps the previous task
    revision available for ECS rolling-deployment rollback. Compatible
    migrations must therefore remain backward-compatible with the immediately
    previous application revision.
    """
    try:
        plan = build_migration_plan()

        db = await get_readiness_database()
        async with session_scope(db, None) as session:
            if uses_fleet_readiness():
                return await fleet_migrations_current(session, plan, dict(envvars.process_environment()))
            return await database_migrations_current(session, plan)
    except ExtensionMigrationError as exc:
        logger.error(
            "Migration readiness configuration is invalid",
            event="database.migration_readiness.config_invalid",
            data=exception_log_data(exc),
        )
        return False
    except DATABASE_CONNECTIVITY_ERRORS as exc:
        logger.warning(
            "Migration readiness check failed",
            event="database.migration_readiness.failed",
            data=exception_log_data(exc),
        )
        return False
