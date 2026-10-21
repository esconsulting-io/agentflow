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

import argparse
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
    """Compose the process exactly as server startup does before anything is hashed.

    The catalog revision fingerprints loaded extensions, their content roots and
    the registered tools. A sync that skipped any of these would select a
    revision no server with the same configuration can ever match.
    """
    from framework.bootstrap.catalog_readiness import register_catalog_modules

    register_catalog_modules()

    # The model catalog gate fails closed so a server that never ran the ASGI
    # lifespan cannot serve an unloaded catalog. This entrypoint validates
    # guardrail/helper models against the code registry only, which is fully
    # populated at import time -- so it opts in explicitly, the same way the
    # lifespan does after loading.
    from framework.llm.model_registry import set_model_catalog_ready

    set_model_catalog_ready(True)


async def _sync_system_catalog(database_url: str, *, compatible_revisions: tuple[str, ...] | None = None):
    from framework.database.connection import get_database, tenant_context

    tenant_name = _resolve_tenant_name(database_url)
    if not tenant_name:
        raise RuntimeError("TENANT is required or DATABASE_URL must include a database name")

    async with tenant_context(tenant_name):
        db = await get_database()
        if not db:
            raise RuntimeError("Failed to connect to database")

        from framework.bootstrap.tenant_bootstrap import bootstrap_tenant

        return await bootstrap_tenant(db, select_revision=True, compatible_revisions=compatible_revisions)


async def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-revision", action="store_true", help="Print this composition's catalog revision")
    parser.add_argument(
        "--compatible-revision",
        action="append",
        default=[],
        help="Allow exactly these proven-compatible compositions to serve the selected catalog "
        "(default: the previously completed revision and the ones it kept, so a rolling deploy keeps old "
        "replicas serving, also while this sync runs; an explicit list answers 503 on every replica until "
        "the sync completes)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Select with no compatible revisions: every replica answers 503 while this sync runs and replicas of "
        "any other revision until replaced (maintenance-window deploys; also CATALOG_SYNC_STRICT=true)",
    )
    args = parser.parse_args(argv)
    strict = args.strict or os.environ.get("CATALOG_SYNC_STRICT", "").lower() in {"1", "true", "yes", "on"}
    if strict and args.compatible_revision:
        parser.error("strict selection (--strict / CATALOG_SYNC_STRICT) cannot be combined with --compatible-revision")
    import re

    if any(not re.fullmatch(r"[0-9a-f]{64}", revision) for revision in args.compatible_revision):
        parser.error("compatible revisions must be exact lowercase SHA-256 digests")
    register_runtime_catalog_modules()
    if args.print_revision:
        from framework.bootstrap.catalog_readiness import catalog_revision

        print(catalog_revision())
        return 0

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        return 1

    from asyncpg.exceptions import DataError as AsyncPGDataError
    from sqlalchemy.exc import SQLAlchemyError

    from framework.bootstrap.tenant_bootstrap import TenantBootstrapError

    try:
        # None keeps the previously completed revisions compatible; an empty
        # tuple is the strict selection.
        compatible_revisions = tuple(args.compatible_revision) if strict or args.compatible_revision else None
        result = await _sync_system_catalog(database_url, compatible_revisions=compatible_revisions)
    except (RuntimeError, ValueError, OSError, TenantBootstrapError, SQLAlchemyError, AsyncPGDataError) as exc:
        logger.error(f"System catalog sync failed: {exc}")
        return 1
    finally:
        from framework.database.connection import close_database
        from framework.utils.redis_pool import close_shared_redis
        from framework.utils.shared_cache import close_shared_cache_clients

        # Maintenance owns these clients too; drain them before asyncio.run
        # destroys the event loop, on both convergence success and failure.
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
