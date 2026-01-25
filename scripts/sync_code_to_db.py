#!/usr/bin/env python3
"""
Incrementally sync code-defined agents/tools into an existing tenant DB.

Goal:
- Upsert system/code agents + tools from decorators (no destructive resets)
- Keep user-created/dynamic objects intact

Typical usage:
  TENANT=agentflow DATABASE_URL=postgresql://... python scripts/sync_code_to_db.py
"""

import argparse
import asyncio
import os

# Add project root to path for imports (match other scripts).
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def _run(*, sync_agents: bool, sync_tools: bool, rebuild_relationships: bool) -> None:
    # Import inside to avoid side effects unless running.
    if sync_agents:
        from scripts.seed_system_agents import seed_agents

        await seed_agents(
            dry_run=False,
            sync_relationships=True,
            rebuild_relationships=rebuild_relationships,
        )

    if sync_tools:
        from scripts.seed_system_tools import seed_tools

        await seed_tools()


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Incrementally sync code-defined agents/tools into the current tenant DB."
    )
    parser.add_argument(
        "--no-agents",
        action="store_true",
        help="Skip syncing agents/sub-agents/relationships.",
    )
    parser.add_argument(
        "--no-tools",
        action="store_true",
        help="Skip syncing tools.",
    )
    parser.add_argument(
        "--rebuild-relationships",
        action="store_true",
        help="Rebuild MainAgent->sub-agent relationships for system/code agents (non-destructive for dynamic agents).",
    )
    args = parser.parse_args()

    if not os.getenv("TENANT"):
        logger.warning("TENANT not set; ensure database is tenant-scoped correctly.")
    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required")

    await _run(
        sync_agents=not args.no_agents,
        sync_tools=not args.no_tools,
        rebuild_relationships=bool(args.rebuild_relationships),
    )


if __name__ == "__main__":
    asyncio.run(main())

