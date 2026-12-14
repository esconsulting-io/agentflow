#!/usr/bin/env python3
"""Run existing scheduled reporting for one configured tenant, without paid jobs.

Uses the existing usage_summary_daily schedule and atomic execution claims.
Projects financial receipts only; does not activate jobs, migrate, enroll funders, or execute arbitrary handlers.
"""

import argparse
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.billing.usage_summary import handle_usage_summary_daily
from framework.extensions.loader import load_configured_extensions
from framework.logging.enhanced_logger import get_logger
from framework.services.outbox_service import OutboxQueue
from framework.workers.outbox_worker import poll_tenant as poll_financial_outbox, run_financial_projection_worker
from framework.workers.scheduled_job_registry import register_job_handler
from framework.workers.scheduled_job_worker import ScheduledJobLane, poll_tenant

logger = get_logger()


async def _reporting_loop(tenant: str, *, once: bool = False) -> None:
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


async def run(tenant: str, *, once: bool = False) -> None:
    load_configured_extensions()
    register_job_handler("usage_summary_daily", handle_usage_summary_daily)
    logger.info("Reporting-only worker started", data={"tenant": tenant, "once": once})
    if once:
        await poll_financial_outbox(tenant, queue=OutboxQueue.FINANCIAL_PROJECTIONS)
        await _reporting_loop(tenant, once=True)
        return
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(run_financial_projection_worker(lambda: [tenant]), name="reporting-financial-projection")
        tasks.create_task(_reporting_loop(tenant), name="reporting-scheduled-rollup")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--once", action="store_true", help="Poll due reporting jobs once; does not force a backfill")
    args = parser.parse_args()
    if not args.tenant.strip():
        parser.error("tenant must not be empty")
    asyncio.run(run(args.tenant, once=args.once))
