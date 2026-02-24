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
from urllib.parse import urlparse

# Add project root to path for imports (match other scripts).
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv

load_dotenv(dotenv_path=project_root / ".env")

from framework.database.connection import get_current_tenant, set_current_tenant
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def _run(
    *,
    sync_agents: bool,
    sync_tools: bool,
    rebuild_relationships: bool,
    prune_missing_tools: bool,
) -> None:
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

        await seed_tools(prune_missing=prune_missing_tools)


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
    parser.add_argument(
        "--prune-missing-tools",
        action="store_true",
        help="Deactivate missing system tools and stale agent tool assignments.",
    )
    args = parser.parse_args()

    resolved_tenant = (os.getenv("TENANT") or "").strip()
    if not resolved_tenant:
        db_url = os.getenv("DATABASE_URL", "")
        parsed = urlparse(db_url) if db_url else None
        inferred_tenant = (parsed.path or "").lstrip("/") if parsed else ""
        if inferred_tenant:
            resolved_tenant = inferred_tenant
            os.environ["TENANT"] = inferred_tenant
            logger.info(f"TENANT not set; inferred TENANT='{inferred_tenant}' from DATABASE_URL")
        else:
            logger.warning("TENANT not set; ensure database is tenant-scoped correctly.")
    if not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required")

    original_context_tenant = get_current_tenant()
    if resolved_tenant:
        set_current_tenant(resolved_tenant)
    try:
        await _run(
            sync_agents=not args.no_agents,
            sync_tools=not args.no_tools,
            rebuild_relationships=bool(args.rebuild_relationships),
            prune_missing_tools=bool(args.prune_missing_tools),
        )
    finally:
        set_current_tenant(original_context_tenant)


if __name__ == "__main__":
    asyncio.run(main())

