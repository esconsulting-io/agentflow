#!/usr/bin/env python3
"""Complete the legacy budget-attribution backfill for one tenant database.

Step 3 of the exact execution-spend cutover in ``docs/deployment.md`` requires
this backfill to finish with every writer stopped. The only other caller of the
driver is the post-deploy scheduled job, which runs inside a live worker -- this
CLI is how an operator drives it under maintenance instead.

It is deliberately not wired into ``scripts/db_migrate.py``: driving the
backfill from the deployment path is what timed the migration task out, and
``tests/unit/scripts/test_db_migrate.py`` keeps it out of there.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import json
import os
import sys

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.activation import MAX_ACTIVATION_BATCH_SIZE, drive_legacy_budget_backfill

_REMAINING_SQL = sa.text(
    """
    SELECT COUNT(*) AS historical_usage_events_requiring_backfill
    FROM llm_usage_events
    WHERE budget_subject_key IS NULL
    """
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-url",
        default=os.getenv("DATABASE_URL"),
        help="Async SQLAlchemy URL for the tenant database (defaults to $DATABASE_URL)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MAX_ACTIVATION_BATCH_SIZE,
        help=f"Rows attributed per batch (1..{MAX_ACTIVATION_BATCH_SIZE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report how many rows still need attribution and attribute none of them",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    if not args.database_url:
        print(
            json.dumps({"status": "rejected", "error": "--database-url or DATABASE_URL is required"}, sort_keys=True),
            file=sys.stderr,
        )
        return 2
    engine = create_async_engine(args.database_url)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        if args.dry_run:
            async with session_factory() as session:
                remaining = (await session.execute(_REMAINING_SQL)).scalar_one()
            result: dict[str, object] = {"status": "dry_run", "rows_remaining": remaining}
        else:
            progress = await drive_legacy_budget_backfill(session_factory, batch_size=args.batch_size)
            result = {
                "status": progress.outcome,
                "state": progress.state,
                "rows_backfilled": progress.rows_backfilled,
                "elapsed_seconds": progress.elapsed_seconds,
            }
        print(json.dumps(result, sort_keys=True))
        return 0
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
