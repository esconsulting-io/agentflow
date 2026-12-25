#!/usr/bin/env python3
"""Prove that every way the application resolves its database lands on the disposable one.

Setting ``DATABASE_URL`` is not enough to isolate a local run: tenant
connections prefer ``AURORA_*`` when those are set, and a developer's shell or
``.env`` may carry them. ``run_local.sh`` pins every such variable and then
runs this check before migrating or seeding anything. It resolves the database
URL the same ways the application, the migrations and tenant provisioning do,
with ``.env`` loaded the way they load it, and requires each one to

- point at a loopback address on the port the wrapper published, and
- reach a server carrying the marker the wrapper set inside its own container.

The second check is what tells the wrapper's container apart from any other
PostgreSQL that happens to listen on that port.
"""

import argparse
import asyncio
import os
from pathlib import Path
import sys

import asyncpg
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
MARKER_SETTING = "agentflow_load.run"


def resolved_urls(tenant: str) -> dict[str, str]:
    from agentflow_core.database.connection import _build_tenant_database_url
    from agentflow_core.database.tenant_provisioning import TenantProvisioner
    from agentflow_core.tenant_discovery import build_tenant_database_url

    return {
        "application tenant connections": _build_tenant_database_url(tenant),
        "tenant migrations": build_tenant_database_url(tenant),
        "tenant provisioning": TenantProvisioner()._get_tenant_connection_string(tenant),
        "DATABASE_URL": os.environ["DATABASE_URL"],
    }


async def marker_at(url: str) -> str | None:
    parsed = make_url(url).set(drivername="postgresql")
    connection = await asyncpg.connect(parsed.render_as_string(hide_password=False), timeout=10)
    try:
        return await connection.fetchval("SELECT current_setting($1, true)", MARKER_SETTING)
    finally:
        await connection.close()


def problems(urls: dict[str, str], *, tenant: str, port: int, marker: str) -> list[str]:
    found = []
    for use, url in urls.items():
        parsed = make_url(url)
        where = f"{parsed.host}:{parsed.port}/{parsed.database}"
        if parsed.host not in LOOPBACK or parsed.port != port or parsed.database != tenant:
            found.append(f"{use} resolve to {where}, not the disposable database on localhost:{port}/{tenant}")
            continue
        try:
            actual = asyncio.run(marker_at(url))
        except (OSError, asyncpg.PostgresError) as error:
            found.append(f"{use} resolve to {where}, which could not be checked: {error}")
            continue
        if actual != marker:
            found.append(f"{use} resolve to {where}, which is not the database this run started")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--port", type=int, required=True, help="Port the disposable PostgreSQL is published on")
    parser.add_argument("--marker", required=True, help="Value the wrapper set inside its own container")
    args = parser.parse_args()
    load_dotenv(REPO_ROOT / ".env")
    try:
        destinations = resolved_urls(args.tenant)
    except ValueError as exc:
        print(f"Refusing to continue: {exc}", file=sys.stderr)
        return 1
    found = problems(destinations, tenant=args.tenant, port=args.port, marker=args.marker)
    if found:
        print("Refusing to continue; the run is not isolated:", file=sys.stderr)
        print("\n".join(f"  {line}" for line in found), file=sys.stderr)
        return 1
    print(f"Database destination verified: localhost:{args.port}/{args.tenant}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
