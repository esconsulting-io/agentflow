#!/usr/bin/env python3
"""Metadata-only legacy extraction inventory; explicit confirmation queues or cancels durable work."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.connection import tenant_context
from framework.knowledge.legacy_extraction_backfill import (
    enqueue_legacy_extraction,
    enqueue_legacy_extraction_page,
    inventory_legacy_extractions,
    legacy_extraction_status,
    request_legacy_extraction_cancel,
)


async def run(args):
    async with tenant_context(args.tenant):
        if args.enqueue or args.enqueue_page or args.cancel_job:
            if args.confirm_tenant != args.tenant:
                raise ValueError("Mutations require exact tenant confirmation")
            if args.cancel_job:
                await request_legacy_extraction_cancel(args.cancel_job, kb_id=args.kb_id)
                return {"job_id": args.cancel_job, "status": "cleanup_requested"}
            if args.enqueue_page:
                if args.document_id is not None or args.job_id is not None:
                    raise ValueError("Page admission cannot select an individual document or job")
                return await enqueue_legacy_extraction_page(args.kb_id, after=args.after, limit=args.limit)
            if args.document_id is None:
                raise ValueError("Enqueue requires an exact inventoried document id")
            job_id = await enqueue_legacy_extraction(args.kb_id, args.document_id)
            return await legacy_extraction_status(job_id)
        if args.job_id:
            status = await legacy_extraction_status(args.job_id)
            if status["kb_id"] != args.kb_id:
                raise ValueError("Job belongs to a different KB")
            return status
        return await inventory_legacy_extractions(args.kb_id, after=args.after, limit=args.limit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--kb-id", required=True)
    parser.add_argument("--document-id")
    parser.add_argument("--job-id")
    parser.add_argument("--after")
    parser.add_argument("--limit", type=int, default=100)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--enqueue", action="store_true")
    action.add_argument("--enqueue-page", action="store_true")
    action.add_argument("--cancel-job")
    parser.add_argument("--confirm-tenant")
    try:
        result = asyncio.run(run(parser.parse_args()))
    except Exception as error:  # noqa: BLE001 - never print source paths, storage credentials or driver diagnostics
        print(json.dumps({"status": "refused", "error_type": type(error).__name__}))
        raise SystemExit(2) from None
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
