"""Inspect conversation_parts for the latest conversation to debug timeline issues."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def inspect():
    engine = create_async_engine("postgresql+asyncpg://postgres:postgres@localhost:5432/syncly")
    async with engine.connect() as conn:
        # Find the latest conversation
        r = await conn.execute(
            text("""
            SELECT conversation_id, title, created_at
            FROM conversations
            ORDER BY created_at DESC
            LIMIT 3
        """)
        )
        convos = r.all()
        print("=== Recent Conversations ===")
        for c in convos:
            print(f"  {c[0][:30]}... | {c[1]} | {c[2]}")

        if not convos:
            print("No conversations found")
            return

        conv_id = convos[0][0]
        print(f"\n=== Parts for: {conv_id} ===")
        header = (
            f"{'seq':>4} | {'part_type':<10} | {'call_id':<24} | "
            f"{'parent_call_id':<24} | {'tool_name':<20} | "
            f"{'status':<10} | content"
        )
        print(header)
        print("-" * len(header))

        r = await conn.execute(
            text("""
            SELECT seq, part_type, call_id, parent_call_id, root_call_id,
                   tool_name, status, content
            FROM conversation_parts
            WHERE conversation_id = :cid
            ORDER BY seq
        """),
            {"cid": conv_id},
        )
        parts = r.all()

        for p in parts:
            seq, ptype, cid, pcid, rcid, tname, status, content = p
            cid_s = (cid or "")[:24]
            pcid_s = (pcid or "NULL")[:24]
            tname_s = (tname or "")[:20]
            status_s = (status or "")[:10]
            content_s = (content or "")[:80].replace("\n", " ")
            print(f"{seq:>4} | {ptype:<10} | {cid_s:<24} | {pcid_s:<24} | {tname_s:<20} | {status_s:<10} | {content_s}")

        # Group by parent
        print("\n=== Parts grouped by parent_call_id ===")
        r = await conn.execute(
            text("""
            SELECT parent_call_id, part_type, COUNT(*)
            FROM conversation_parts
            WHERE conversation_id = :cid
            GROUP BY parent_call_id, part_type
            ORDER BY parent_call_id NULLS FIRST, part_type
        """),
            {"cid": conv_id},
        )
        for row in r.all():
            pcid = (row[0] or "NULL")[:40]
            print(f"  parent={pcid} | type={row[1]:<10} | count={row[2]}")

    await engine.dispose()


asyncio.run(inspect())
