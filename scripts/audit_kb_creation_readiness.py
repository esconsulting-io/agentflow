"""Dry-run or apply the historical KB readiness audit for one tenant database."""

from __future__ import annotations

import argparse
import asyncio
import json

from framework.database.connection import tenant_context
from framework.knowledge.creation import audit_legacy_kb_readiness


async def _run(tenant: str, *, apply_quarantine: bool) -> None:
    async with tenant_context(tenant):
        result = await audit_legacy_kb_readiness(apply_quarantine=apply_quarantine)
    print(json.dumps(result, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("tenant")
    parser.add_argument("--apply-quarantine", action="store_true")
    args = parser.parse_args()
    asyncio.run(_run(args.tenant, apply_quarantine=args.apply_quarantine))


if __name__ == "__main__":
    main()
