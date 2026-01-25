#!/usr/bin/env python3
"""
Exhaustive timeline reconstruction test (DB-only, deterministic seq ordering).

Creates a single conversation with:
- one root assistant message (msg_asst_{root_call_id})
- a nested sub-agent tool_call and a nested tool inside it
- tool result messages (hidden in UI; rendered via timeline)

Verifies that:
- seq values are correctly assigned and monotonically increasing
- The /timeline endpoint returns messages ordered by seq
- unifiedEvents within each assistant message are ordered by seq

Then loads the canonical /timeline payload-building logic and prints:
- raw DB rows (messages + tool_calls) with seq values
- resulting UI message IDs + unifiedEvents summary with seq ordering
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

# Allow running as a script: ensure repo root is on sys.path
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from framework.database.connection import get_database
from framework.models.enums import ExecutionType, MessageRole
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService


CONVERSATION_ID = "conv_exhaustive_ui_view_001"
ROOT_CALL_ID = "call_root_exhaustive_001"
SUBAGENT_CALL_ID = "call_subagent_exhaustive_001"
NESTED_TOOL_CALL_ID = "call_tool_exhaustive_001"


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat()


async def _get_any_tenant_and_user() -> tuple[str, str | None]:
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database is not PostgreSQL (missing async_session_factory)")
    async with db.async_session_factory() as session:
        tenant_row = (await session.execute(text("SELECT id FROM tenants LIMIT 1"))).first()
        if not tenant_row:
            raise RuntimeError("No tenants found in DB.")
        tenant_id = str(tenant_row[0])
        user_row = (
            await session.execute(
                text("SELECT id FROM users WHERE tenant_id = :tenant_id LIMIT 1"),
                {"tenant_id": tenant_id},
            )
        ).first()
        user_id = str(user_row[0]) if user_row else None
    return tenant_id, user_id


async def reset_conversation(conversation_id: str) -> None:
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        return
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM tool_calls WHERE conversation_id = :cid"), {"cid": conversation_id})
        await session.execute(text("DELETE FROM messages WHERE conversation_id = :cid"), {"cid": conversation_id})
        await session.execute(text("DELETE FROM conversations WHERE conversation_id = :cid"), {"cid": conversation_id})
        await session.commit()


async def create_conversation_fixture() -> None:
    """
    Create a test conversation with interleaved messages and tool calls.
    
    Sequence (seq values assigned in order):
    - seq 0: user message
    - seq 1: assistant message (with tool_calls reference)
    - seq 2: sub-agent tool_call start
    - seq 3: nested tool_call start
    - seq 4: nested tool_call complete
    - seq 5: sub-agent tool_call complete
    - seq 6: assistant message update (final response)
    """
    tenant_id, user_id = await _get_any_tenant_and_user()

    await ConversationService.create_conversation(
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=CONVERSATION_ID,
        title="Exhaustive Timeline Test",
        metadata={"created_by": "exhaustive_ui_view_test.py"},
    )

    # User message (seq=0)
    await ConversationService.add_user_message(
        conversation_id=CONVERSATION_ID,
        content="Please call a sub-agent, which will call a tool, then answer.",
        message_id="msg_user_exhaustive_001",
        metadata={"timestamp": _utc_now_iso()},
        seq=0,
    )

    # Root assistant message (seq=1)
    await ConversationService.add_message(
        conversation_id=CONVERSATION_ID,
        role=MessageRole.ASSISTANT,
        content="",
        message_id=f"msg_asst_{ROOT_CALL_ID}",
        tool_calls=[
            {
                "id": SUBAGENT_CALL_ID,
                "type": "function",
                "function": {"name": "SalesforceAgent", "arguments": json.dumps({"q": "demo"})},
            }
        ],
        metadata={"has_tool_calls": True, "timestamp": _utc_now_iso()},
        seq=1,
        call_id=ROOT_CALL_ID,
        root_call_id=ROOT_CALL_ID,
    )

    # Tool call records (sub-agent + nested tool) with seq values
    await ExecutionService.start_execution(
        call_id=SUBAGENT_CALL_ID,
        conversation_id=CONVERSATION_ID,
        tool_name="SalesforceAgent",
        execution_type=ExecutionType.SUB_AGENT,
        input_data={"q": "demo"},
        message_id=f"msg_asst_{ROOT_CALL_ID}",
        parent_call_id=ROOT_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        call_depth=1,
        display_metadata={"display_name": "Salesforce Agent", "icon": "user-group"},
        seq=2,
    )

    await ExecutionService.start_execution(
        call_id=NESTED_TOOL_CALL_ID,
        conversation_id=CONVERSATION_ID,
        tool_name="run_soql_query",
        execution_type=ExecutionType.TOOL,
        input_data={"query": "SELECT Id, Name FROM Account LIMIT 1"},
        message_id=f"msg_asst_{ROOT_CALL_ID}",
        parent_call_id=SUBAGENT_CALL_ID,
        root_call_id=ROOT_CALL_ID,
        call_depth=2,
        display_metadata={"display_name": "SOQL Query", "icon": "magnifying-glass"},
        seq=3,
    )

    # Complete nested tool then sub-agent
    await ExecutionService.complete_execution(
        call_id=NESTED_TOOL_CALL_ID,
        output_data={"result": {"records": [{"Id": "001xx", "Name": "Acme"}]}, "type": "json"},
        status="completed",
    )
    await ExecutionService.complete_execution(
        call_id=SUBAGENT_CALL_ID,
        output_data={"result": "Sub-agent done", "type": "string"},
        status="completed",
    )

    # Update root assistant message in-place with final content (seq stays 1)
    await ConversationService.update_message(
        message_id=f"msg_asst_{ROOT_CALL_ID}",
        content="Final answer: sub-agent ran and tool returned Acme.",
        metadata={"is_final_response": True, "timestamp": _utc_now_iso()},
    )


def _print_raw(messages: list[Any], tool_calls: list[Any]) -> None:
    print("\n=== RAW messages (ordered by seq) ===")
    for i, m in enumerate(messages):
        role = m.role.value if hasattr(m.role, "value") else str(m.role)
        print(
            f"{i:02d} seq={m.seq} id={m.message_id} role={role} depth={m.call_depth} "
            f"parent={m.parent_call_id} tool_call_id={m.tool_call_id} call_id={m.call_id} "
            f"root_call_id={m.root_call_id} tool_calls={(len(m.tool_calls) if m.tool_calls else 0)}"
        )

    print("\n=== RAW tool_calls (ordered by seq) ===")
    for tc in tool_calls:
        # db returns dicts or objects
        if isinstance(tc, dict):
            print(
                f"seq={tc.get('seq')} call_id={tc.get('call_id')} tool={tc.get('tool_name')} "
                f"exec={tc.get('execution_type')} root={tc.get('root_call_id')} "
                f"parent={tc.get('parent_call_id')} depth={tc.get('call_depth')} status={tc.get('status')}"
            )
        else:
            print(
                f"seq={tc.seq} call_id={tc.call_id} tool={tc.tool_name} exec={tc.execution_type} "
                f"root={tc.root_call_id} parent={tc.parent_call_id} depth={tc.call_depth} status={tc.status}"
            )


def _verify_seq_ordering(messages: list[Any], tool_calls: list[Any]) -> None:
    """Verify that seq values are monotonically increasing."""
    print("\n=== VERIFYING SEQ ORDERING ===")
    
    # Check messages are ordered by seq
    msg_seqs = [m.seq for m in messages]
    print(f"Message seq values: {msg_seqs}")
    assert msg_seqs == sorted(msg_seqs), f"Messages not ordered by seq: {msg_seqs}"
    
    # Check tool_calls are ordered by seq
    if tool_calls:
        tc_seqs = [tc.seq if hasattr(tc, 'seq') else tc.get('seq') for tc in tool_calls]
        print(f"Tool call seq values: {tc_seqs}")
        assert tc_seqs == sorted(tc_seqs), f"Tool calls not ordered by seq: {tc_seqs}"
    
    print("✓ All sequences are monotonically ordered")


def _verify_unified_events_ordering(ui_messages: list[dict[str, Any]]) -> None:
    """Verify that unifiedEvents within each message are ordered by seq."""
    print("\n=== VERIFYING UNIFIED EVENTS ORDERING ===")
    
    for m in ui_messages:
        if m["role"] != "assistant":
            continue
        events = m.get("unifiedEvents") or []
        if not events:
            continue
        
        event_seqs = [e.get("seq", 0) for e in events]
        print(f"  Message {m['id']}: event seq values = {event_seqs}")
        
        # Events should be sorted by seq
        assert event_seqs == sorted(event_seqs), f"Events not ordered by seq: {event_seqs}"
    
    print("✓ All unifiedEvents are ordered by seq")


async def run() -> None:
    await reset_conversation(CONVERSATION_ID)
    await create_conversation_fixture()

    db = await get_database()
    messages = await db.get_conversation_messages(CONVERSATION_ID, limit=1000, offset=0)
    tool_calls = await db.get_conversation_tool_calls(CONVERSATION_ID, limit=1000, offset=0)
    metrics = await db.get_conversation_metrics(CONVERSATION_ID)

    _print_raw(messages, tool_calls)
    
    # Verify seq ordering at DB level
    _verify_seq_ordering(messages, tool_calls)

    # Build the UI payload via backend's canonical builder (now /timeline endpoint logic)
    from app.endpoints.conversations import _build_timeline

    ui_messages = _build_timeline(messages=messages, tool_calls=tool_calls, metrics=metrics)

    print("\n=== TIMELINE VIEW messages ===")
    for i, m in enumerate(ui_messages):
        print(f"{i:02d} seq={m.get('seq')} id={m['id']} role={m['role']} unifiedEvents={len(m.get('unifiedEvents') or [])}")
        if m["role"] == "assistant":
            # Show a short event summary with seq values
            events = m.get("unifiedEvents") or []
            summary = [(e.get("seq"), e.get("type"), e.get("call_type"), e.get("call_name")) for e in events]
            print("    events (seq, type, call_type, call_name):", summary[:8])

    # Verify unifiedEvents ordering
    _verify_unified_events_ordering(ui_messages)

    # Assertions (raise if broken)
    assert [m["role"] for m in ui_messages] == ["user", "assistant"]
    assert ui_messages[1]["content"].startswith("Final answer:")
    assert any(e.get("call_type") == "sub_agent" for e in ui_messages[1]["unifiedEvents"])
    assert any(e.get("call_type") == "tool" for e in ui_messages[1]["unifiedEvents"])
    
    # Verify seq values are present
    assert ui_messages[0].get("seq") == 0, "User message should have seq=0"
    assert ui_messages[1].get("seq") == 1, "Assistant message should have seq=1"

    print("\n✅ Exhaustive timeline reconstruction test passed (with deterministic seq ordering).")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()

