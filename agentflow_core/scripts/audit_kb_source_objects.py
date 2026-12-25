#!/usr/bin/env python3
"""Audit one tenant's KB source objects and print explicit repair actions.

Website findings use the existing durable KB refresh operation. URL, file, and
text findings require re-ingestion from the original source. This command does
not reconstruct source documents from indexed chunks and does not mutate data.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import os

from dotenv import load_dotenv

from agentflow_core.database.connection import tenant_context, validate_tenant_name
from agentflow_core.knowledge.kb_source_object_audit import audit_kb_source_objects


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", default=os.getenv("TENANT"), help="Tenant database and S3 namespace")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--include-ok", action="store_true", help="Print healthy documents too")
    return parser.parse_args()


async def _run(args: argparse.Namespace) -> int:
    if not isinstance(args.tenant, str) or not args.tenant or args.tenant != args.tenant.strip():
        raise ValueError("--tenant must be a non-empty, trimmed tenant name")
    if validate_tenant_name(args.tenant) != args.tenant:
        raise ValueError("--tenant must already be a canonical lowercase tenant name")

    counts: dict[str, int] = {}
    async with tenant_context(args.tenant):
        async for record in audit_kb_source_objects(
            tenant_id=args.tenant,
            batch_size=args.batch_size,
            concurrency=args.concurrency,
        ):
            counts[record.status] = counts.get(record.status, 0) + 1
            if args.include_ok or record.status != "ok":
                print(json.dumps(asdict(record), sort_keys=True))

    print(json.dumps({"summary": counts, "tenant": args.tenant}, sort_keys=True))
    return 0 if not any(status != "ok" and count for status, count in counts.items()) else 2


def main() -> int:
    load_dotenv()
    return asyncio.run(_run(_arguments()))


if __name__ == "__main__":
    raise SystemExit(main())
