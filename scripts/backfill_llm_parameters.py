"""Inspect or retain historical, content-free LLM parameters in bounded transactions."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.connection import close_database, tenant_context
from framework.services.llm_parameter_receipts import backfill_parameter_page


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--tenant", required=True)
    result.add_argument("--after", help="Exact next_after cursor returned by the previous invocation")
    result.add_argument("--page-size", type=int, default=200, choices=range(1, 1001), metavar="1..1000")
    result.add_argument("--max-pages", type=int, default=100, choices=range(1, 1001), metavar="1..1000")
    result.add_argument("--apply", action="store_true", help="Persist the inspected parameters; omission only inspects")
    return result


async def run(arguments: argparse.Namespace) -> None:
    after = arguments.after
    try:
        async with tenant_context(arguments.tenant):
            for _ in range(arguments.max_pages):
                page = await backfill_parameter_page(after=after, page_size=arguments.page_size, apply=arguments.apply)
                print(json.dumps(page), flush=True)
                after = page["next_after"]
                if page["complete"]:
                    return
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(run(parser().parse_args()))
