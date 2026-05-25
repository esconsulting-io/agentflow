#!/usr/bin/env python3
"""
CLI wrapper for tenant bootstrap.

Runs the idempotent bootstrap_tenant function from the command line.
This is a convenience script for deployment and local development —
the same function runs automatically on server startup.

Usage:
    uv run python scripts/seed_system_agents.py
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


async def _bootstrap_system_data(database_url: str):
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


async def main():
    from dotenv import load_dotenv

    load_dotenv()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        sys.exit(1)

    from agents import register_agent_implementations

    register_agent_implementations()

    from framework.tools.discovery import import_internal_capability_modules, import_tool_modules

    import_internal_capability_modules()
    import_tool_modules("tools")

    try:
        result = await _bootstrap_system_data(database_url)
    except (RuntimeError, ValueError, OSError) as exc:
        logger.error(f"Bootstrap failed: {exc}")
        sys.exit(1)

    logger.info(
        f"Bootstrap complete: {result.agents_upserted} agents upserted, "
        f"{result.orphans_deleted} orphans deleted, "
        f"{result.relationships_synced} relationships, {result.kbs_synced} KBs, "
        f"{result.counts_updated} counts updated"
    )
    if result.errors:
        for err in result.errors:
            logger.error(f"  - {err}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
