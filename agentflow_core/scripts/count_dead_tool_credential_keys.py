#!/usr/bin/env python3
"""Count, per tenant, the stored rows that still carry tool credential keys no code reads.

Read-only: every query runs in a read-only transaction that is rolled back. Tenants resolve like
``agentflow_core/scripts/migrate_tenants.py`` (``TENANT``, then ``TENANT_NAMES`` / ``TENANT_DATABASES``, then database
discovery). Migration ``0353_strip_dead_tool_credential_keys`` removes every key counted here.

Usage: ``uv run python scripts/count_dead_tool_credential_keys.py``
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
from typing import Any

from dotenv import load_dotenv
import sqlalchemy as sa

from agentflow_core.database.connection import close_database, get_database, tenant_context
from agentflow_core.tenant_discovery import resolve_tenants

COUNT_TOOL_KEYS_SQL = """
SELECT
    count(*) FILTER (WHERE configuration ? 'credentials') AS tools_with_credentials,
    count(*) FILTER (WHERE jsonb_typeof(configuration -> 'credentials') = 'object') AS tools_with_credentials_object,
    count(*) FILTER (WHERE configuration ? 'credential_requirements') AS tools_with_credential_requirements
FROM tools
WHERE jsonb_typeof(configuration) = 'object'
"""

COUNT_JOB_KEYS_SQL = """
SELECT
    count(*) FILTER (
        WHERE jsonb_typeof(metadata -> 'config') = 'object'
          AND metadata -> 'config' ? 'mcp_use_user_credential'
    ) AS jobs_with_config_mcp_use_user_credential,
    count(*) FILTER (
        WHERE jsonb_typeof(metadata #> '{config,tool_runtime}') = 'object'
          AND metadata #> '{config,tool_runtime}' ? 'mcp_use_user_credential'
    ) AS jobs_with_tool_runtime_mcp_use_user_credential
FROM batch_jobs
"""


async def count_tenant(tenant: str) -> dict[str, Any]:
    """Return the dead-key row counts for one tenant without writing."""
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            try:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
                tool_counts = (await session.execute(sa.text(COUNT_TOOL_KEYS_SQL))).mappings().one()
                job_counts = (await session.execute(sa.text(COUNT_JOB_KEYS_SQL))).mappings().one()
            finally:
                await session.rollback()
    return {"tenant": tenant, "counts": {**tool_counts, **job_counts}, "error": None}


async def count_tenants(tenants: Sequence[str]) -> list[dict[str, Any]]:
    reports = []
    for tenant in tenants:
        try:
            reports.append(await count_tenant(tenant))
        except Exception as exc:  # noqa: BLE001 - report each tenant's failure by type, without connection details
            reports.append({"tenant": tenant, "counts": None, "error": type(exc).__name__})
        finally:
            await close_database()
    return reports


async def _async_main() -> int:
    tenants = resolve_tenants()
    if not tenants:
        raise ValueError("No tenant databases resolved")
    reports = await count_tenants(tenants)
    print(json.dumps({"audit": "dead_tool_credential_keys", "tenants": reports}, sort_keys=True))
    return 0 if all(report["error"] is None for report in reports) else 1


def main() -> int:
    load_dotenv()
    return asyncio.run(_async_main())


if __name__ == "__main__":
    raise SystemExit(main())
