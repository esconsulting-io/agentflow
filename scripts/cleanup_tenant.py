#!/usr/bin/env python3
"""
Drop a tenant's PostgreSQL database.

Intentionally destructive: removes the entire tenant database (schema + data).
Re-run scripts/migrate_tenants.py afterwards to recreate the database with a
fresh schema if needed.

Safety guards:
- --confirm <tenant> must match --tenant exactly. Prevents drops from a typo
  or stale shell history.
- Hard-coded refusal for admin databases (postgres, rdsadmin, template0/1).
- PROTECTED_TENANTS env var (comma-separated) blocks additional names.
- --dry-run prints the plan without executing anything.

Examples:
    # Safe preview
    uv run python scripts/cleanup_tenant.py --tenant acme_test --dry-run

    # Actually drop
    uv run python scripts/cleanup_tenant.py --tenant acme_test --confirm acme_test

    # Lock production tenants out of accidental drops
    PROTECTED_TENANTS=customer_a,customer_b uv run python scripts/cleanup_tenant.py ...

Connection settings mirror scripts/migrate_tenants.py: AURORA_ENDPOINT /
AURORA_USERNAME / AURORA_PASSWORD (preferred) or DATABASE_URL (fallback).
The admin database name is taken from POSTGRES_ADMIN_DB (default: postgres).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
import logging
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.migrate_tenants import (  # noqa: E402  - import after sys.path setup
    build_admin_database_url,
    normalize_tenant_name,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

AdminConnector = Callable[[str], AbstractContextManager[Any]]

# Names we will refuse to drop under any circumstance. Postgres ships with a
# few system databases that must never be touched, and dropping the admin DB
# we are connected through would orphan the cluster.
HARD_PROTECTED = frozenset({"postgres", "rdsadmin", "template0", "template1"})


def get_protected_tenants(env: Mapping[str, str] | None = None) -> set[str]:
    """Return the set of tenant names that may never be dropped."""
    env_map = env or os.environ
    raw = env_map.get("PROTECTED_TENANTS", "").strip()
    extra = {token.strip().lower() for token in raw.split(",") if token.strip()}
    admin_db = env_map.get("POSTGRES_ADMIN_DB", "postgres").strip().lower() or "postgres"
    return set(HARD_PROTECTED) | extra | {admin_db}


def _default_admin_connector(url: str) -> AbstractContextManager[Any]:
    """Open an autocommit psycopg connection. Lazy-imported so tests can inject a fake."""
    import psycopg

    # DROP DATABASE cannot run inside a transaction block — autocommit is required.
    return psycopg.connect(url, autocommit=True)


def _database_exists(cur: Any, tenant: str) -> bool:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (tenant,))
    return cur.fetchone() is not None


def _list_active_connections(cur: Any, tenant: str) -> list[int]:
    cur.execute(
        "SELECT pid FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
        (tenant,),
    )
    return [row[0] for row in cur.fetchall()]


def drop_tenant_database(
    tenant: str,
    *,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    connector: AdminConnector | None = None,
) -> bool:
    """
    Drop the tenant's database after terminating active connections to it.

    Returns True if the database was dropped (or already absent). Raises on
    connection or permission errors so the caller surfaces them as a failure.
    """
    tenant = normalize_tenant_name(tenant)
    admin_url = build_admin_database_url(env=env)
    open_connection = connector or _default_admin_connector

    with open_connection(admin_url) as conn, conn.cursor() as cur:
        if not _database_exists(cur, tenant):
            logger.info("Database does not exist for tenant '%s' — nothing to drop", tenant)
            return True

        active_pids = _list_active_connections(cur, tenant)
        if active_pids:
            verb = "Would terminate" if dry_run else "Terminating"
            logger.info("%s %d active connection(s) to '%s'", verb, len(active_pids), tenant)
            if not dry_run:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (tenant,),
                )

        if dry_run:
            logger.info('[dry-run] Would execute: DROP DATABASE "%s"', tenant)
            return True

        # normalize_tenant_name restricts characters to [a-z0-9_-], so the
        # double-quoted identifier below cannot contain a closing quote.
        cur.execute(f'DROP DATABASE "{tenant}"')
        logger.info("Dropped database for tenant '%s'", tenant)
        return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Drop a tenant's PostgreSQL database (destructive).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--tenant", required=True, help="Tenant slug (also the database name) to drop.")
    parser.add_argument(
        "--confirm",
        default=None,
        help="Must equal --tenant. Required unless --dry-run is passed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan without dropping anything.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        tenant = normalize_tenant_name(args.tenant)
    except ValueError as exc:
        logger.error("Invalid tenant name: %s", exc)
        return 2

    protected = get_protected_tenants()
    if tenant in protected:
        logger.error(
            "Refusing to drop protected tenant '%s' (admin DB or listed in PROTECTED_TENANTS)",
            tenant,
        )
        return 2

    if not args.dry_run:
        if not args.confirm:
            logger.error("Refusing to drop without --confirm. Re-run with --confirm %s to proceed.", tenant)
            return 2
        try:
            confirm_normalized = normalize_tenant_name(args.confirm)
        except ValueError as exc:
            logger.error("Invalid --confirm value: %s", exc)
            return 2
        if confirm_normalized != tenant:
            logger.error(
                "Confirmation mismatch: --tenant '%s' but --confirm '%s'. Aborting.",
                tenant,
                args.confirm,
            )
            return 2

    logger.info("=" * 60)
    logger.info("Drop tenant database: %s%s", tenant, " (dry-run)" if args.dry_run else "")
    logger.info("=" * 60)

    try:
        success = drop_tenant_database(tenant, dry_run=args.dry_run)
    except Exception as exc:
        logger.error("Failed to drop tenant database '%s': %s", tenant, exc, exc_info=True)
        return 1

    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
