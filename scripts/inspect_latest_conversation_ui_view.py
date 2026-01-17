#!/usr/bin/env python3
"""
Inspect latest conversation in Postgres and compare:
- raw DB messages/tool_calls
- canonical UI-view builder output

This helps debug cases where UI refresh hides assistant content even though it exists in DB.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from sqlalchemy import text

# Allow running as a script: ensure repo root is on sys.path
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from framework.database.connection import get_database


def _short(s: Any, n: int = 120) -> str:
    if s is None:
        return "None"
    t = str(s)
    t = t.replace("\n", "\\n")
    return t if len(t) <= n else t[: n - 3] + "..."


async def main() -> None:
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database is not PostgreSQL (missing async_session_factory)")

    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT conversation_id
                    FROM conversations
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """
                )
            )
        ).first()
        if not row:
            print("No conversations found.")
            return
        conversation_id = str(row[0])

    messages = await db.get_conversation_messages(conversation_id, limit=2000, offset=0)
    tool_calls = await db.get_conversation_tool_calls(conversation_id, limit=2000, offset=0)
    metrics = await db.get_conversation_metrics(conversation_id)

    print(f"\n=== Latest conversation_id: {conversation_id} ===\n")

    print("=== RAW messages (DB) ===")
    for i, m in enumerate(messages):
        role = m.role.value if hasattr(m.role, "value") else str(m.role)
        meta = m.metadata if isinstance(m.metadata, dict) else {}
        call_id = meta.get("call_id")
        content_len = len(m.content or "")
        tool_calls_len = len(m.tool_calls or [])
        print(
            f"{i:02d} id={m.message_id} role={role} content_len={content_len} "
            f"tool_calls_len={tool_calls_len} call_depth={m.call_depth} parent={m.parent_call_id} "
            f"tool_call_id={m.tool_call_id} meta.call_id={call_id}"
        )
        if role == "assistant":
            print(f"    content[:120]={_short(m.content)}")

    print("\n=== RAW tool_calls (DB) ===")
    for i, tc in enumerate(tool_calls):
        print(
            f"{i:02d} call_id={tc.call_id} type={tc.execution_type.value} name={tc.tool_name} "
            f"root={tc.root_call_id} parent={tc.parent_call_id} depth={tc.call_depth} status={tc.status} "
            f"output_present={tc.output_data is not None}"
        )

    from app.endpoints.conversations import _build_ui_view_messages

    ui_messages = _build_ui_view_messages(messages=messages, tool_calls=tool_calls, metrics=metrics)

    print("\n=== UI VIEW messages (builder output) ===")
    for i, m in enumerate(ui_messages):
        content_len = len((m.get("content") or ""))
        tool_calls_len = len(m.get("tool_calls") or [])
        events_len = len(m.get("unifiedEvents") or [])
        print(
            f"{i:02d} id={m.get('id')} role={m.get('role')} content_len={content_len} "
            f"tool_calls_len={tool_calls_len} unifiedEvents={events_len}"
        )
        if m.get("role") == "assistant":
            print(f"    content[:120]={_short(m.get('content'))}")
            # show last few events
            tail = (m.get("unifiedEvents") or [])[-6:]
            simplified = [(e.get("type"), e.get("call_type"), e.get("call_name")) for e in tail]
            print("    unifiedEvents_tail:", simplified)


if __name__ == "__main__":
    asyncio.run(main())

