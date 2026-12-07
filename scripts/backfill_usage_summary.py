#!/usr/bin/env python3
"""Explicit, resumable closed-day reporting backfill for one configured tenant.

Not run by migrations, startup, or chat. Each day commits independently; a
failure can safely be retried. Uses the normal tenant database resolver.
"""

import argparse
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.billing.usage_summary import refresh_usage_summary_day, refresh_usage_summary_hour
from framework.database.connection import get_database, tenant_context


async def run(tenant: str, max_days: int, *, durations: bool = False) -> None:
    async with tenant_context(tenant):
        db = await get_database()
        # At most 24 live-day hours; each publishes independently. Historical
        # backlog must never prevent the current-day cache from catching up.
        for _ in range(24):
            async with db.async_session_factory() as session, session.begin():
                hour = await refresh_usage_summary_hour(session, tenant=tenant)
            print({"tenant": tenant, "refreshed_hour": hour.isoformat() if hour is not None else None}, flush=True)
            if hour is None:
                break
        for _ in range(max_days):
            async with db.async_session_factory() as session, session.begin():
                day = await refresh_usage_summary_day(session, tenant=tenant, backfill_durations=durations)
            print({"tenant": tenant, "refreshed_day": day.isoformat() if day is not None else None}, flush=True)
            if day is None:
                break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--max-days", type=int, default=1)
    parser.add_argument(
        "--durations", action="store_true", help="Also refresh existing days missing duration statistics"
    )
    args = parser.parse_args()
    if not 1 <= args.max_days <= 366:
        parser.error("max-days must be between 1 and 366")
    asyncio.run(run(args.tenant, args.max_days, durations=args.durations))
