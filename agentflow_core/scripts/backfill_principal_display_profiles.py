"""Backfill initial runtime-session profiles for one explicit tenant.

Ledger labels and refreshed snapshots lack fresh actor-profile evidence and
remain unresolved until a verified authentication supplies a name.
"""

import argparse
import asyncio

from agentflow_core.database.connection import get_async_session, tenant_context, validate_tenant_name
from agentflow_core.database.principal_display_backfill import backfill_profile_page


async def backfill(tenant: str, batch_size: int) -> None:
    count = 0
    async with tenant_context(validate_tenant_name(tenant)):
        after = None
        while True:
            async with get_async_session() as session:
                after, accepted = await backfill_profile_page(
                    session,
                    tenant_name=tenant,
                    after=after,
                    limit=batch_size,
                )
                await session.commit()
            count += accepted
            if after is None:
                break
    print(f"Processed {count} verified profile observations for {tenant}; reruns are idempotent.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--batch-size", type=int, choices=range(1, 5001), default=500, metavar="1..5000")
    args = parser.parse_args()
    asyncio.run(backfill(args.tenant, args.batch_size))
