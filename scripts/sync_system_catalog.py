#!/usr/bin/env python3
"""Deploy-safe system catalog sync for one tenant.

This command converges code-defined agents, tools, prompt defaults, skills,
artifacts, scheduled jobs, and system KB metadata/assignments. It deliberately
does not index system KB sources, crawl websites, initialize embedders, or write
vectors; use ``scripts/reindex_system_kbs.py`` for that operational phase.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

import asyncio
import os
from urllib.parse import urlparse

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _resolve_tenant_name(database_url: str) -> str | None:
    tenant_name = os.environ.get("TENANT")
    if tenant_name:
        return tenant_name
    return (urlparse(database_url).path or "").lstrip("/") or None


def register_runtime_catalog_modules() -> None:
    """Import code-defined runtime modules needed by bootstrap catalog sync."""
    from framework.extensions import load_configured_extensions

    load_configured_extensions()

    from framework.prompts.blocks import discover_extension_prompts

    discover_extension_prompts()

    from agents import register_agent_implementations

    register_agent_implementations()

    from framework.tools.discovery import import_internal_tool_modules, import_tool_modules

    import_internal_tool_modules()
    import_tool_modules("tools")

    from framework.toolkits.discovery import import_toolkit_modules

    import_toolkit_modules()

    from framework.extensions.contributions import extension_contribution_registry

    extension_contribution_registry.apply_client_overrides()

    # The model catalog gate fails closed so a server that never ran the ASGI
    # lifespan cannot serve an unloaded catalog. This entrypoint validates
    # guardrail/helper models against the code registry only, which is fully
    # populated at import time -- so it opts in explicitly, the same way the
    # lifespan does after loading.
    from framework.llm.model_registry import set_model_catalog_ready

    set_model_catalog_ready(True)


async def _sync_system_catalog(database_url: str):
    from framework.database.connection import get_database, tenant_context

    tenant_name = _resolve_tenant_name(database_url)
    if not tenant_name:
        raise RuntimeError("TENANT is required or DATABASE_URL must include a database name")

    async with tenant_context(tenant_name):
        db = await get_database()
        if not db:
            raise RuntimeError("Failed to connect to database")

        from framework.bootstrap.tenant_bootstrap import bootstrap_tenant

        return await bootstrap_tenant(db)


async def main() -> int:
    from dotenv import load_dotenv

    load_dotenv()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        return 1

    register_runtime_catalog_modules()

    from asyncpg.exceptions import DataError as AsyncPGDataError
    from sqlalchemy.exc import SQLAlchemyError

    from framework.bootstrap.tenant_bootstrap import TenantBootstrapError

    try:
        result = await _sync_system_catalog(database_url)
    except (RuntimeError, ValueError, OSError, TenantBootstrapError, SQLAlchemyError, AsyncPGDataError) as exc:
        logger.error(f"System catalog sync failed: {exc}")
        return 1
    finally:
        from framework.database.connection import close_database
        from framework.utils.redis_pool import close_shared_redis
        from framework.utils.shared_cache import close_shared_cache_clients

        cleanup = await asyncio.gather(
            close_database(), close_shared_redis(), close_shared_cache_clients(), return_exceptions=True
        )
        for failure in cleanup:
            if isinstance(failure, BaseException):
                logger.warning(f"System catalog sync cleanup failed: {type(failure).__name__}")

    if result.deferred:
        logger.error("System catalog sync deferred: another owner is converging this tenant; retry after it finishes")
        return 1

    logger.info(
        f"System catalog sync complete: {result.agents_upserted} agents upserted, "
        f"{result.orphans_deleted} orphans deleted, "
        f"{result.relationships_synced} relationships, {result.tools_synced} tool sync changes, "
        f"{result.kbs_synced} KBs, {result.skills_synced} skills, {result.artifacts_synced} artifacts, "
        f"{result.counts_updated} counts updated"
    )
    if result.errors:
        for err in result.errors:
            logger.error(f"  - {err}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
