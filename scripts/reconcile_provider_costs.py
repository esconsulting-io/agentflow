#!/usr/bin/env python3
"""Compare one provider billing scope's closed UTC billing day with its AgentFlow ledger."""

import argparse
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.billing.provider_reconciliation import compare_day, provider_billing_headers


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--billing-scope-id", required=True)
    parser.add_argument("--provider", required=True, choices=["openai", "anthropic", "bedrock"])
    parser.add_argument(
        "--provider-scope",
        required=True,
        help="OpenAI project ID, Anthropic workspace ID or dedicated Bedrock cost allocation tag value",
    )
    parser.add_argument("--day", type=date.fromisoformat, default=datetime.now(timezone.utc).date() - timedelta(days=1))
    parser.add_argument("--alert-threshold-percent", default="0")
    args = parser.parse_args()
    try:
        args.alert_threshold_percent = Decimal(args.alert_threshold_percent)
        if not args.alert_threshold_percent.is_finite() or args.alert_threshold_percent < 0:
            raise ValueError
    except (InvalidOperation, ValueError):
        parser.error("--alert-threshold-percent must be a finite nonnegative percentage")
    async with httpx.AsyncClient(headers=provider_billing_headers(args.provider)) as client:
        result = await compare_day(client, **vars(args))
    print(json.dumps(result))
    if result["alert"]:
        return 3
    return 4 if result["status"] == "no_activity" else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
