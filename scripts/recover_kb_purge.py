#!/usr/bin/env python3
"""Read-only by default; reconcile only exact tenant-bound, externally verified orphan intent inventories."""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.connection import tenant_context
from framework.knowledge.kb_purge_recovery import OrphanVerification, inventory_kb_purge, reconcile_kb_purge


async def run(args: argparse.Namespace) -> dict:
    async with tenant_context(args.tenant):
        if args.verification is None:
            return await inventory_kb_purge(args.deletion_id, kind=args.kind)
        verification = OrphanVerification.model_validate_json(Path(args.verification).read_text())
        if (
            args.confirm_tenant != args.tenant
            or verification.deletion_id != args.deletion_id
            or verification.kind != args.kind
        ):
            raise ValueError("Reconciliation requires exact tenant confirmation and deletion identity")
        return await reconcile_kb_purge(verification)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--deletion-id", required=True, type=UUID)
    parser.add_argument("--kind", choices=("knowledge_base", "objects"), default="knowledge_base")
    parser.add_argument(
        "--verification", help="JSON proof prepared after verified process stop/drain and storage quiescence"
    )
    parser.add_argument("--confirm-tenant")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args))
    except Exception as error:  # noqa: BLE001 - operator boundary must not print private database diagnostics.
        print(json.dumps({"status": "refused", "error_type": type(error).__name__}))
        raise SystemExit(2) from None
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
