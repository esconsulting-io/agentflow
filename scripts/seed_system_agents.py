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

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def main():
    from dotenv import load_dotenv

    load_dotenv()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        sys.exit(1)

    from agents import register_agent_implementations
    from framework.database.connection import get_database

    register_agent_implementations()

    from framework.tools.discovery import import_internal_capability_modules, import_tool_modules

    import_internal_capability_modules()
    import_tool_modules("tools")

    db = await get_database()
    if not db:
        logger.error("Failed to connect to database")
        sys.exit(1)

    from framework.bootstrap.tenant_bootstrap import bootstrap_tenant

    result = await bootstrap_tenant(db)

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
