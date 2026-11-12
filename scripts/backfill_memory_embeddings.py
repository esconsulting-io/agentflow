#!/usr/bin/env python3
"""Backfill archival-memory embeddings and their exact model provenance.

Hybrid archival recall embeds ``kind='archival'`` rows on write, but rows that
predate migration ``0108_memory_archival_embedding`` (or any row whose write
ran before this feature shipped) have a NULL vector and are reachable only via
the keyword branch. This script embeds those rows with the default memory
embedder and stores the vector plus model atomically. It is idempotent: it only
touches rows whose vector is missing or whose model differs from the pinned
memory model, so a model change re-embeds every incompatible row.

Usage:
  DATABASE_URL=postgresql+asyncpg://... TENANT=agentflow \\
      uv run python scripts/backfill_memory_embeddings.py --apply \\
      --batch-size 16 --pause-seconds 1
"""

import argparse
import asyncio
import json
from math import isfinite
import os
from pathlib import Path
import sys
import traceback
from typing import Any

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from framework.context.tool_context import service_principal_context
from framework.database.connection import get_database, tenant_context
from framework.memory.embedding import embed_memory_contents, resolve_memory_embedding_model
from framework.memory.recall import vector_literal

# Each batch is embedded in one request. Archival content is capped at 8000
# chars (~2.7K tokens worst case), so this stays well under the embedder's
# ~300K-token-per-request ceiling (32 * 2.7K ~= 86K) instead of risking a 400
# that aborts the whole run. Model-aware paging keeps re-runs idempotent
# regardless of batch size.
_DEFAULT_BATCH_SIZE = 32
_MAX_BATCH_SIZE = 32
_DEFAULT_PAUSE_SECONDS = 0.25
_MAX_STABILIZATION_PASSES = 3
# Exit codes: 0 = complete, 1 = archival rows still require embedding,
# 2 = the run itself failed (bad configuration, provider/database error). A
# failure must never read as "work remains", or monitoring would wait on a
# pending count that no later pass can reduce.
_EXIT_FAILED = 2


def _batch_size(value: str) -> int:
    parsed = int(value)
    if parsed < 1 or parsed > _MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(f"batch size must be between 1 and {_MAX_BATCH_SIZE}")
    return parsed


def _pause_seconds(value: str) -> float:
    parsed = float(value)
    if not isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("pause seconds must be finite and non-negative")
    return parsed


async def _count_pending(db: Any, owner_user_id: str | None, embedding_model: str) -> int:
    async with db.async_session_factory() as session:
        return int(
            (
                await session.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM memories
                        WHERE kind = 'archival'
                          AND deleted_at IS NULL
                          AND (CAST(:owner_user_id AS text) IS NULL OR owner_user_id = :owner_user_id)
                          AND (
                              content_embedding IS NULL
                              OR content_embedding_model IS DISTINCT FROM :embedding_model
                          )
                        """
                    ),
                    {"embedding_model": embedding_model, "owner_user_id": owner_user_id},
                )
            ).scalar_one()
        )


async def run(
    apply: bool,
    *,
    owner_user_id: str | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    pause_seconds: float = 0.0,
) -> int:
    if batch_size < 1 or batch_size > _MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {_MAX_BATCH_SIZE}")
    if not isfinite(pause_seconds) or pause_seconds < 0:
        raise ValueError("pause_seconds must be finite and non-negative")
    db = await get_database()
    embedding_model = await resolve_memory_embedding_model()

    if not apply:
        pending_total = await _count_pending(db, owner_user_id, embedding_model)
        print(f"archival_rows_requiring_embedding={pending_total}")
        print("dry_run=true (pass --apply to persist embeddings)")
        return 1 if pending_total else 0

    embedded_total = 0
    for pass_number in range(1, _MAX_STABILIZATION_PASSES + 1):
        last_id: str | None = None
        embedded_this_pass = 0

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
                                  AND (CAST(:owner_user_id AS text) IS NULL OR owner_user_id = :owner_user_id)
                                  AND (
                                      content_embedding IS NULL
                                      OR content_embedding_model IS DISTINCT FROM :embedding_model
                                  )
                                  AND (
                                      CAST(:last_id AS text) IS NULL
                                      OR id > CAST(:last_id AS uuid)
                                  )
                                ORDER BY id
                                LIMIT :limit
                                """
                            ),
                            {
                                "embedding_model": embedding_model,
                                "owner_user_id": owner_user_id,
                                "last_id": last_id,
                                "limit": batch_size,
                            },
                        )
                    )
                    .mappings()
                    .all()
                )

                if not rows:
                    break

            # Do provider I/O after the read transaction is released. The write
            # predicate below rejects any row changed while embeddings were built.
            vectors = await embed_memory_contents([row["content"] for row in rows], model=embedding_model)
            payload = [
                {
                    "memory_id": row["id"],
                    "content": row["content"],
                    "embedding": vector_literal(vector),
                    "embedding_model": embedding_model,
                }
                for row, vector in zip(rows, vectors, strict=True)
            ]
            last_id = rows[-1]["id"]
            async with db.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        WITH payload AS (
                            SELECT memory_id, content, embedding, embedding_model
                            FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS item(
                                memory_id text,
                                content text,
                                embedding text,
                                embedding_model text
                            )
                        )
                        UPDATE memories AS memory
                        SET content_embedding = CAST(payload.embedding AS vector),
                            content_embedding_model = payload.embedding_model
                        FROM payload
                        WHERE memory.id = CAST(payload.memory_id AS uuid)
                          AND (CAST(:owner_user_id AS text) IS NULL OR memory.owner_user_id = :owner_user_id)
                          AND memory.content = payload.content
                          AND memory.kind = 'archival'
                          AND memory.deleted_at IS NULL
                          AND (
                              memory.content_embedding IS NULL
                              OR memory.content_embedding_model IS DISTINCT FROM payload.embedding_model
                          )
                        RETURNING memory.id
                        """
                    ),
                    {"payload": json.dumps(payload), "owner_user_id": owner_user_id},
                )
                updated_count = len(result.scalars().all())
                await session.commit()
                embedded_this_pass += updated_count
                embedded_total += updated_count
                print(f"embedded_batch={updated_count} attempted_batch={len(rows)} embedded_total={embedded_total}")
            if pause_seconds > 0:
                # Do not occupy a database connection while pacing provider work.
                await asyncio.sleep(pause_seconds)

        pending_total = await _count_pending(db, owner_user_id, embedding_model)
        print(f"stabilization_pass={pass_number} archival_rows_requiring_embedding={pending_total}")
        if pending_total == 0:
            print(f"embedded_total={embedded_total}")
            return 0
        if embedded_this_pass == 0:
            break

    print(f"embedded_total={embedded_total}")
    print("backfill_incomplete=true")
    return 1


async def run_for_tenant(
    tenant: str,
    *,
    apply: bool,
    owner_user_id: str | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    pause_seconds: float = 0.0,
) -> int:
    """Run the backfill with the same tenant and budget authority as a service worker."""
    if apply:
        await start_funder_runtime()
    try:
        async with tenant_context(tenant):
            with service_principal_context(tenant):
                return await run(
                    apply=apply,
                    owner_user_id=owner_user_id,
                    batch_size=batch_size,
                    pause_seconds=pause_seconds,
                )
    finally:
        if apply:
            await close_funder_runtime()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist embeddings; without this flag report pending rows and exit 1 while work remains",
    )
    parser.add_argument(
        "--owner-user-id",
        help="Restrict inspection or backfill to one memory owner within the selected tenant",
    )
    parser.add_argument(
        "--batch-size",
        type=_batch_size,
        default=_DEFAULT_BATCH_SIZE,
        help=f"Rows embedded per provider request (1-{_MAX_BATCH_SIZE}; default: {_DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--pause-seconds",
        type=_pause_seconds,
        default=_DEFAULT_PAUSE_SECONDS,
        help=f"Delay between applied batches (default: {_DEFAULT_PAUSE_SECONDS})",
    )
    args = parser.parse_args()

    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL not set — abort.")
        raise SystemExit(_EXIT_FAILED)
    tenant = os.getenv("TENANT")
    if not tenant:
        print("TENANT not set — abort.")
        raise SystemExit(_EXIT_FAILED)

    # The standalone process owns its budget-admission runtime. The service
    # principal supplies the trusted tenant budget context required before any
    # embedding provider dispatch can be armed.
    try:
        exit_code = asyncio.run(
            run_for_tenant(
                tenant,
                apply=args.apply,
                owner_user_id=args.owner_user_id,
                batch_size=args.batch_size,
                pause_seconds=args.pause_seconds,
            )
        )
    except Exception:  # noqa: BLE001 - any failure must exit distinctly from pending work.
        traceback.print_exc()
        print("backfill_failed=true")
        raise SystemExit(_EXIT_FAILED) from None
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
