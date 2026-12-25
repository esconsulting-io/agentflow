#!/usr/bin/env python3
"""Count personal Wiki pages stored in the legacy ``wiki:unpartitioned:v1`` namespace, per tenant and owner.

With ``RUNTIME_SCOPE_PARTITIONING_ENABLED`` on, the runtime reads and writes personal Wiki pages only in the partition
of the user's verified account or HQ scope, never in the legacy namespace, so pages stored there are invisible. This
script reports how many there are so the owner can decide what happens to them before the flag is turned on.

Read-only: every query runs in a ``READ ONLY`` transaction that is rolled back; nothing is written. Tenants resolve like
``agentflow_core/scripts/migrate_tenants.py`` (``TENANT``, then ``TENANT_NAMES`` /
``TENANT_DATABASES``, then database discovery).
Output is one JSON document on stdout.

Usage:
    uv run python scripts/manual/count_legacy_wiki_pages.py
    TENANT=acme uv run python scripts/manual/count_legacy_wiki_pages.py
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from dotenv import load_dotenv
import sqlalchemy as sa

from agentflow_core.database.connection import close_database, get_database, tenant_context
from agentflow_core.database.wiki_store import UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY
from agentflow_core.tenant_discovery import resolve_tenants

LEGACY_PAGES_BY_OWNER_SQL = sa.text(
    """
    SELECT pages.owner_user_id,
           count(*) AS pages,
           max(pages.updated_at) AS last_updated_at,
           (
               SELECT count(*) FROM wiki_page_versions versions
               WHERE versions.owner_user_id = pages.owner_user_id
                 AND versions.scope_partition_key = :legacy
           ) AS versions
    FROM wiki_pages pages
    WHERE pages.scope_partition_key = :legacy
    GROUP BY pages.owner_user_id
    ORDER BY pages.owner_user_id
    """
)

LEGACY_VERSIONS_WITHOUT_PAGES_SQL = sa.text(
    """
    SELECT count(*) FROM wiki_page_versions versions
    WHERE versions.scope_partition_key = :legacy
      AND NOT EXISTS (
          SELECT 1 FROM wiki_pages pages
          WHERE pages.owner_user_id = versions.owner_user_id AND pages.scope_partition_key = :legacy
      )
    """
)


async def count_tenant(tenant: str) -> dict[str, Any]:
    """Return the legacy-namespace page and version counts of one tenant."""
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            try:
                owners = (
                    await session.execute(LEGACY_PAGES_BY_OWNER_SQL, {"legacy": UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY})
                ).all()
                orphan_versions = await session.scalar(
                    LEGACY_VERSIONS_WITHOUT_PAGES_SQL, {"legacy": UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY}
                )
            finally:
                await session.rollback()
    return {
        "tenant": tenant,
        "owners": len(owners),
        "pages": sum(row.pages for row in owners),
        "versions_of_owners_with_pages": sum(row.versions for row in owners),
        "versions_of_owners_without_pages": orphan_versions,
        "by_owner": [
            {
                "owner_user_id": row.owner_user_id,
                "pages": row.pages,
                "versions": row.versions,
                "last_updated_at": row.last_updated_at.isoformat(),
            }
            for row in owners
        ],
    }


async def main() -> None:
    load_dotenv()
    tenants = resolve_tenants()
    try:
        results = [await count_tenant(tenant) for tenant in tenants]
    finally:
        await close_database()
    print(
        json.dumps(
            {
                "legacy_partition_key": UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY,
                "tenants": results,
                "total_pages": sum(result["pages"] for result in results),
                "total_owners": sum(result["owners"] for result in results),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
