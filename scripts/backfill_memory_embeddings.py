#!/usr/bin/env python3
"""Backfill ``content_embedding`` for archival memories missing a vector.

Hybrid archival recall embeds ``kind='archival'`` rows on write, but rows that
predate migration ``0108_memory_archival_embedding`` (or any row whose write
ran before this feature shipped) have a NULL vector and are reachable only via
the keyword branch. This script embeds those rows with the default memory
embedder and stores the vector. It is idempotent: it only touches archival rows
where ``content_embedding IS NULL``, so re-running it picks up whatever remains.

Usage:
  DATABASE_URL=postgresql+asyncpg://... TENANT=syncly \\
      uv run python scripts/backfill_memory_embeddings.py --apply
"""

import argparse
import asyncio
import os
from pathlib import Path
import sys

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_database, tenant_context
from framework.memory.embedding import embed_memory_contents
from framework.memory.recall import vector_literal

# Each batch is embedded in one request. Archival content is capped at 8000
# chars (~2.7K tokens worst case), so this stays well under the embedder's
# ~300K-token-per-request ceiling (32 * 2.7K ~= 86K) instead of risking a 400
# that aborts the whole run. The WHERE content_embedding IS NULL paging keeps
# re-runs idempotent regardless of batch size.
_BATCH_SIZE = 32


async def run(apply: bool) -> int:
    db = await get_database()
    pending_total = 0
    embedded_total = 0

    while True:
        async with db.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id::text AS id, content
                            FROM memories
                            WHERE kind = 'archival'
                              AND deleted_at IS NULL
                              AND content_embedding IS NULL
                            ORDER BY created_at
                            LIMIT :limit
                            """
                        ),
                        {"limit": _BATCH_SIZE},
                    )
                )
                .mappings()
                .all()
            )

            if not rows:
                break

            pending_total += len(rows)
            if not apply:
                # Dry run: count only. Stop after the first page — the WHERE
                # clause is non-progressing without writes, so paging would loop.
                break

            vectors = await embed_memory_contents([row["content"] for row in rows])
            for row, vector in zip(rows, vectors, strict=True):
                await session.execute(
                    text("UPDATE memories SET content_embedding = CAST(:embedding AS vector) WHERE id = :id"),
                    {"embedding": vector_literal(vector), "id": row["id"]},
                )
            await session.commit()
            embedded_total += len(rows)
            print(f"embedded_batch={len(rows)} embedded_total={embedded_total}")

    if not apply:
        print(f"archival_rows_missing_embedding={pending_total}")
        print("dry_run=true (pass --apply to persist embeddings)")
        return 0

    print(f"embedded_total={embedded_total}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Persist embeddings (otherwise dry-run count)")
    args = parser.parse_args()

    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL not set — abort.")
        raise SystemExit(1)
    tenant = os.getenv("TENANT")
    if not tenant:
        print("TENANT not set — abort.")
        raise SystemExit(1)

    async def _main() -> int:
        # Scope the DB to the tenant and expose the same tenant id to the
        # embedder so BYO model/key/budget resolution matches runtime writes.
        async with tenant_context(tenant):
            set_tenant_context(tenant, None)
            return await run(apply=args.apply)

    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
