#!/usr/bin/env python3
"""
Wipe conversation persistence data from Postgres.

This is intentionally destructive and intended for local/dev only.
It deletes conversation history so we can validate reconstruction behavior from a clean slate.
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import text

# Allow running as a script: ensure repo root is on sys.path
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from framework.database.connection import get_database


async def wipe() -> None:
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database is not PostgreSQL (missing async_session_factory)")

    async with db.async_session_factory() as session:
        counts_before = {}
        for table in ["conversations", "messages", "tool_calls", "execution_metrics", "attachments"]:
            row = (await session.execute(text(f"SELECT COUNT(*) FROM {table}"))).first()
            counts_before[table] = int(row[0]) if row else 0

        # Conversations cascade to messages/tool_calls/execution_metrics/attachments via FKs.
        # Keep it explicit and deterministic.
        await session.execute(text("TRUNCATE TABLE conversations CASCADE"))
        await session.commit()

        counts_after = {}
        for table in ["conversations", "messages", "tool_calls", "execution_metrics", "attachments"]:
            row = (await session.execute(text(f"SELECT COUNT(*) FROM {table}"))).first()
            counts_after[table] = int(row[0]) if row else 0

    print("=== Wipe complete ===")
    print("Before:", counts_before)
    print("After: ", counts_after)


def main() -> None:
    asyncio.run(wipe())


if __name__ == "__main__":
    main()

