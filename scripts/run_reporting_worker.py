#!/usr/bin/env python3
"""Run existing scheduled reporting for one configured tenant, without paid jobs.

Uses the existing usage_summary_daily schedule and atomic execution claims.
Does not activate jobs, migrate, enroll funders, or drain persistence_outbox.
"""

import argparse
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.billing.usage_summary import handle_usage_summary_daily
from framework.extensions import load_configured_extensions
from framework.logging.enhanced_logger import get_logger
from framework.workers.scheduled_job_worker import ScheduledJobLane, poll_tenant, register_job_handler

logger = get_logger()


async def run(tenant: str, *, once: bool = False) -> None:
    load_configured_extensions(raise_on_failure=True)
    register_job_handler("usage_summary_daily", handle_usage_summary_daily)
    logger.info("Reporting-only worker started", data={"tenant": tenant, "once": once})
    while True:
        try:
            # One tenant and one claimed job at a time; the handler owns bounded,
            # resumable hour/day batches and runs outside the claim transaction.
            await poll_tenant(tenant, lane=ScheduledJobLane.REPORTING)
        except asyncio.CancelledError:
            raise
        except Exception:
            if once:
                raise
            logger.error("Reporting-only tenant poll failed", data={"tenant": tenant}, exc_info=True)
        if once:
            return
        await asyncio.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--once", action="store_true", help="Poll due reporting jobs once; does not force a backfill")
    args = parser.parse_args()
    if not args.tenant.strip():
        parser.error("tenant must not be empty")
    asyncio.run(run(args.tenant, once=args.once))
