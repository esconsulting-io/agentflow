#!/usr/bin/env python3
"""Explicit system KB source reindexing.

This command is intentionally separate from deploy migrations and tenant
bootstrap because it may crawl websites, initialize embedding providers, rebuild
cache fingerprints, and write vectors.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

from framework.logging.enhanced_logger import get_logger
from framework.tenant_discovery import resolve_tenants
from scripts.sync_system_catalog import register_runtime_catalog_modules

logger = get_logger()


def _tenant_resolution_exception_types() -> tuple[type[BaseException], ...]:
    exception_types: tuple[type[BaseException], ...] = (RuntimeError, ValueError, OSError)
    try:
        from psycopg import Error as PsycopgError
    except ImportError:
        return exception_types
    return (*exception_types, PsycopgError)


def _tenant_reindex_exception_types() -> tuple[type[BaseException], ...]:
    exception_types: tuple[type[BaseException], ...] = (RuntimeError, ValueError, OSError, TimeoutError)

    try:
        import httpx
    except ImportError:
        pass
    else:
        exception_types = (*exception_types, httpx.HTTPError)

    try:
        import aiohttp
    except ImportError:
        pass
    else:
        exception_types = (*exception_types, aiohttp.ClientError)

    try:
        from asyncpg.exceptions import DataError as AsyncPGDataError
    except ImportError:
        pass
    else:
        exception_types = (*exception_types, AsyncPGDataError)

    try:
        from sqlalchemy.exc import SQLAlchemyError
    except ImportError:
        pass
    else:
        exception_types = (*exception_types, SQLAlchemyError)

    try:
        from framework.bootstrap.tenant_bootstrap import TenantBootstrapError
        from framework.llm.litellm_errors import litellm_exception_types
    except ImportError:
        return exception_types
    return (*exception_types, TenantBootstrapError, *litellm_exception_types())


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reindex source-backed system knowledge bases")
    parser.add_argument(
        "--tenant",
        action="append",
        dest="tenants",
        help="Tenant database to reindex. Repeat for multiple tenants. Defaults to TENANT/TENANT_NAMES/discovery.",
    )
    parser.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Bypass cache validation and rebuild source-backed indexes.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Continue across tenants after failures. The command still exits non-zero if any tenant fails.",
    )
    return parser.parse_args(argv)


def _resolve_reindex_tenants(explicit_tenants: Sequence[str] | None) -> list[str]:
    if explicit_tenants:
        from framework.tenant_discovery import dedupe_tenants, normalize_tenant_name

        return dedupe_tenants(normalize_tenant_name(tenant) for tenant in explicit_tenants)
    return resolve_tenants()


async def _reindex_tenant(tenant_name: str, *, force_rebuild: bool) -> dict[str, int]:
    from framework.bootstrap.tenant_bootstrap import load_tenant_system_kb_specs
    from framework.database.connection import get_database, tenant_context
    from framework.knowledge.system_kbs import reindex_system_kb_sources

    async with tenant_context(tenant_name):
        db = await get_database()
        tenant_specs = await load_tenant_system_kb_specs(tenant_name)
        return await reindex_system_kb_sources(db, specs=tenant_specs, force_rebuild=force_rebuild)


async def _run(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)
    register_runtime_catalog_modules()

    try:
        tenants = _resolve_reindex_tenants(args.tenants)
    except _tenant_resolution_exception_types() as exc:
        logger.error(f"Failed to resolve tenants for system KB reindexing: {exc}", exc_info=True)
        return 1

    if not tenants:
        logger.warning("No tenants resolved. Nothing to reindex.")
        return 0

    failed_tenants: list[str] = []
    reindex_exception_types = _tenant_reindex_exception_types()
    for tenant_name in tenants:
        try:
            stats = await _reindex_tenant(tenant_name, force_rebuild=args.force_rebuild)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except reindex_exception_types as exc:
            failed_tenants.append(tenant_name)
            logger.error(f"System KB reindex failed for tenant '{tenant_name}': {exc}", exc_info=True)
            if not args.continue_on_error:
                break
            continue

        logger.info(
            f"System KB reindex tenant={tenant_name}: total={stats['source_kbs_total']} "
            f"indexed={stats['source_kbs_indexed']} skipped={stats['source_kbs_skipped']} "
            f"missing={stats['source_kbs_missing']} failed={stats['source_kbs_failed']}"
        )
        if stats["source_kbs_failed"]:
            failed_tenants.append(tenant_name)
            if not args.continue_on_error:
                break

    if failed_tenants:
        logger.error(f"System KB reindex failed for tenant(s): {', '.join(failed_tenants)}")
        return 1
    logger.info("System KB reindex completed successfully")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(argv))


if __name__ == "__main__":
    raise SystemExit(main())
