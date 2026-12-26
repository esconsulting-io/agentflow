#!/usr/bin/env python3
"""Count, and with ``--apply`` release, memory and wiki maintenance claims parked with no recorded effect.

Reconciliation completes a parked claim only from its application outcome, so a claim that holds a frozen review
digest and no application outcome is reported ``unresolved`` on every pass and that operation is never reviewed for
the conversation again. Rejected memory responses and validated wiki no-ops parked this way before their claims were
settled in-process.

A claim qualifies when it holds a frozen review digest, has no recorded application outcome, has been observed
unresolved by at least ``STUCK_CLAIM_OBSERVATIONS`` reconciliation passes, and was parked at least
``--min-age-hours`` ago. Memory and wiki writes record their application outcome in the same transaction as their
rows, so a NULL application outcome proves no write committed under that token. Releasing re-reviews the slice once,
which can repeat one paid review call. The release is token-fenced and applies the standard no-progress accounting
(failure streak and backoff) with ``last_outcome = 'released_stuck_claim'``.

Read-only by default: every query runs in a read-only transaction that is rolled back. Tenants resolve like
``agentflow_core/scripts/migrate_tenants.py`` (``TENANT``, then ``TENANT_NAMES`` / ``TENANT_DATABASES``, then database
discovery).

Usage:
    uv run python scripts/release_stuck_maintenance_claims.py
    uv run python scripts/release_stuck_maintenance_claims.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import json
from typing import Any

from dotenv import load_dotenv
import sqlalchemy as sa

from agentflow_core.database.connection import close_database, get_database, tenant_context
from agentflow_core.maintenance_progress import (
    _NO_PROGRESS_ACCOUNTING_SQL,
    OPERATIONS,
    STUCK_CLAIM_OBSERVATIONS,
    _no_progress_params,
)
from agentflow_core.tenant_discovery import resolve_tenants

RELEASE_OUTCOME = "released_stuck_claim"

_STUCK_CLAIM_PREDICATE = """
p.claim_token IS NOT NULL
AND p.review_digest IS NOT NULL
AND p.application_outcome IS NULL
AND p.reconcile_attempts >= :min_observations
AND p.updated_at < now() - (:min_age_hours * interval '1 hour')
"""

COUNT_SQL = f"""
SELECT p.operation,
       count(*) AS stuck_claims,
       min(p.updated_at) AS oldest_parked_at,
       max(p.reconcile_attempts) AS max_reconcile_attempts
FROM conversation_maintenance_progress p
WHERE {_STUCK_CLAIM_PREDICATE}
GROUP BY p.operation
ORDER BY p.operation
"""

RELEASE_SQL = (
    """
UPDATE conversation_maintenance_progress p
SET claim_token = NULL, claimed_through_seq = NULL, review_digest = NULL,
    claim_scope_partition_key = NULL, application_outcome = NULL,
    last_outcome = :outcome, updated_at = now(),"""
    + _NO_PROGRESS_ACCOUNTING_SQL
    + f"""
WHERE {_STUCK_CLAIM_PREDICATE}
RETURNING p.operation
"""
)


def _min_age_hours(value: str) -> float:
    hours = float(value)
    if hours < 0:
        raise argparse.ArgumentTypeError("--min-age-hours must be zero or more")
    return hours


async def run_tenant(tenant: str, *, apply: bool, min_age_hours: float) -> dict[str, Any]:
    """Count one tenant's stuck claims per operation and, when ``apply`` is set, release them."""
    criteria = {"min_observations": STUCK_CLAIM_OBSERVATIONS, "min_age_hours": min_age_hours}
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            try:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
                counts = (await session.execute(sa.text(COUNT_SQL), criteria)).mappings().all()
            finally:
                await session.rollback()
        released = None
        if apply:
            async with database.async_session_factory() as session:
                result = await session.execute(
                    sa.text(RELEASE_SQL),
                    {
                        **criteria,
                        "outcome": RELEASE_OUTCOME,
                        **_no_progress_params(outcome=RELEASE_OUTCOME, advanced=False),
                    },
                )
                released = dict.fromkeys(sorted(OPERATIONS), 0)
                for (operation,) in result.fetchall():
                    released[operation] += 1
                await session.commit()
    return {
        "tenant": tenant,
        "stuck_claims": {
            row["operation"]: {
                "count": int(row["stuck_claims"]),
                "oldest_parked_at": row["oldest_parked_at"].isoformat(),
                "max_reconcile_attempts": row["max_reconcile_attempts"],
            }
            for row in counts
        },
        "released": released,
        "error": None,
    }


async def run_tenants(tenants: Sequence[str], *, apply: bool, min_age_hours: float) -> list[dict[str, Any]]:
    reports = []
    for tenant in tenants:
        try:
            reports.append(await run_tenant(tenant, apply=apply, min_age_hours=min_age_hours))
        except Exception as exc:  # noqa: BLE001 - report each tenant's failure by type, without connection details
            reports.append({"tenant": tenant, "error": type(exc).__name__})
        finally:
            await close_database()
    return reports


async def _async_main(*, apply: bool, min_age_hours: float) -> int:
    tenants = resolve_tenants()
    if not tenants:
        raise ValueError("No tenant databases resolved")
    reports = await run_tenants(tenants, apply=apply, min_age_hours=min_age_hours)
    print(
        json.dumps(
            {
                "script": "release_stuck_maintenance_claims",
                "apply": apply,
                "min_age_hours": min_age_hours,
                "min_reconcile_observations": STUCK_CLAIM_OBSERVATIONS,
                "tenants": reports,
            },
            sort_keys=True,
        )
    )
    return 0 if all(report["error"] is None for report in reports) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--apply", action="store_true", help="Release the counted claims; without it nothing is written"
    )
    parser.add_argument(
        "--min-age-hours",
        type=_min_age_hours,
        default=24.0,
        help="Only claims parked at least this long ago qualify (default: 24)",
    )
    args = parser.parse_args()
    load_dotenv()
    return asyncio.run(_async_main(apply=args.apply, min_age_hours=args.min_age_hours))


if __name__ == "__main__":
    raise SystemExit(main())
