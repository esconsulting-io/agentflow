"""
Debug script: reproduce and inspect conversation reconstruction from Postgres.

This script creates a deterministic conversation (hardcoded conversation_id),
prints the raw persisted rows (messages + tool_calls), then reconstructs a
UI-visible message list using:
1) the frontend policy (ported from agentflow-ui/src/utils/conversation_policy.ts)
2) the backend /ui-view grouping logic (ported from app/endpoints/conversations.py)

Primary goal: determine whether "duplicate messages after refresh" come from:
- duplicate rows in Postgres (e.g., multiple final assistant messages), or
- reconstruction merge logic failing (e.g., root id inference mismatch).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import text

# Allow running as a script: ensure repo root is on sys.path
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from framework.database.connection import get_database
from framework.models.enums import ExecutionType, MessageRole
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService


CONVERSATION_ID = "conv_debug_reconstruct_001"


class Scenario(str):
    MULTIPLE_FINAL = "multiple_final"
    MISSING_FINAL_CALL_ID = "missing_final_call_id"
    CLEAN = "clean"


@dataclass(frozen=True)
class DbMessage:
    id: str
    role: str
    content: str
    timestamp: str
    tool_calls: list[dict[str, Any]] | None
    tool_call_id: str | None
    parent_call_id: str | None
    call_depth: int
    metadata: dict[str, Any] | None
    llm_params: dict[str, Any] | None


@dataclass(frozen=True)
class DbToolCall:
    call_id: str
    tool_name: str
    execution_type: str
    input: dict[str, Any] | None
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    parent_call_id: str | None
    root_call_id: str | None
    call_depth: int
    started_at: str | None
    completed_at: str | None
    duration_ms: int | None
    status: str | None
    display_metadata: dict[str, Any] | None


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat()


async def _get_any_tenant_and_user() -> tuple[str, str | None]:
    """
    Conversations are tenant-scoped. For a local dev DB we pick any existing tenant/user.
    """
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database is not a PostgreSQLDatabase (missing async_session_factory)")

    async with db.async_session_factory() as session:
        tenant_row = (await session.execute(text("SELECT id FROM tenants LIMIT 1"))).first()
        if not tenant_row:
            raise RuntimeError("No tenants found in DB. Run seed-dev-data or migrations.")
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
    """
    Best-effort cleanup. We delete tool_calls + messages first, then the conversation row.
    """
    db = await get_database()
    if not hasattr(db, "async_session_factory"):
        return

    async with db.async_session_factory() as session:
        await session.execute(
            text("DELETE FROM tool_calls WHERE conversation_id = :cid"),
            {"cid": conversation_id},
        )
        await session.execute(
            text("DELETE FROM messages WHERE conversation_id = :cid"),
            {"cid": conversation_id},
        )
        await session.execute(
            text("DELETE FROM conversations WHERE conversation_id = :cid"),
            {"cid": conversation_id},
        )
        await session.commit()


async def create_repro_conversation(conversation_id: str, scenario: str) -> dict[str, str]:
    """
    Create a minimal persisted conversation shape using the same services as runtime.
    Returns important IDs used during creation.
    """
    tenant_id, user_id = await _get_any_tenant_and_user()

    await ConversationService.create_conversation(
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        title=f"Debug Reconstruct ({scenario})",
        metadata={"created_by": "debug_conversation_reconstruction.py"},
    )

    root_call_id = "call_debug_root_001"
    tool_call_id = "tool_call_debug_001"

    # User message
    await ConversationService.add_user_message(
        conversation_id=conversation_id,
        content="Hello! Please call a tool and then answer.",
        message_id="msg_user_debug_001",
        metadata={"call_id": root_call_id, "timestamp": _utc_now_iso()},
    )

    # Assistant tool-call message (pre-execution)
    await ConversationService.add_assistant_message(
        conversation_id=conversation_id,
        content="(thinking) I'll call a tool.",
        message_id=f"msg_asst_{root_call_id}",
        tool_calls=[
            {
                "id": tool_call_id,
                "type": "function",
                "function": {"name": "debug_tool", "arguments": json.dumps({"q": "ping"})},
            }
        ],
        llm_params={
            "model": "debug-model",
            "tool_choice": "auto",
            "capabilities": {
                "enable_retrieval": False,
                "enable_planning": False,
                "enable_reasoning": False,
                "enable_reflection": False,
            },
        },
        metadata={
            "call_id": root_call_id,
            "parent_call_id": None,
            "has_tool_calls": True,
            "timestamp": _utc_now_iso(),
        },
    )

    # Tool call record + completion
    await ExecutionService.start_execution(
        call_id=tool_call_id,
        conversation_id=conversation_id,
        tool_name="debug_tool",
        execution_type=ExecutionType.TOOL,
        input_data={"q": "ping"},
        message_id=f"msg_asst_{root_call_id}",
        parent_call_id=root_call_id,
        root_call_id=root_call_id,
        call_depth=1,
        display_metadata={"display_name": "Debug Tool", "icon": "wrench-screwdriver"},
    )
    await ExecutionService.complete_execution(
        call_id=tool_call_id,
        output_data={"result": "pong", "type": "string"},
        status="completed",
    )

    # Tool result message
    await ConversationService.add_tool_message(
        conversation_id=conversation_id,
        content="pong",
        tool_call_id=tool_call_id,
        message_id=f"msg_tool_{tool_call_id}",
        parent_call_id=root_call_id,
        call_depth=1,
        metadata={"tool_name": "debug_tool", "timestamp": _utc_now_iso()},
    )

    # Final assistant response message (post-tools)
    final_metadata: dict[str, Any] = {
        "call_id": root_call_id,
        "turn": 1,
        "is_final_response": True,
        "timestamp": _utc_now_iso(),
    }
    if scenario == Scenario.MISSING_FINAL_CALL_ID:
        final_metadata.pop("call_id", None)

    await ConversationService.add_assistant_message(
        conversation_id=conversation_id,
        content="Final answer: pong",
        message_id=f"msg_final_{root_call_id}_1",
        tool_calls=None,
        llm_params={"model": "debug-model", "tool_choice": "none"},
        metadata=final_metadata,
    )

    if scenario == Scenario.MULTIPLE_FINAL:
        await ConversationService.add_assistant_message(
            conversation_id=conversation_id,
            content="Final answer: pong",
            message_id=f"msg_final_{root_call_id}_2",
            tool_calls=None,
            llm_params={"model": "debug-model", "tool_choice": "none"},
            metadata={
                "call_id": root_call_id,
                "turn": 2,
                "is_final_response": True,
                "timestamp": _utc_now_iso(),
            },
        )

    return {"root_call_id": root_call_id, "tool_call_id": tool_call_id}


def _as_message_dicts(messages: Iterable[Any]) -> list[DbMessage]:
    out: list[DbMessage] = []
    for m in messages:
        out.append(
            DbMessage(
                id=m.message_id,
                role=m.role.value if hasattr(m.role, "value") else str(m.role),
                content=m.content,
                timestamp=m.timestamp.isoformat() if m.timestamp else "",
                tool_calls=m.tool_calls,
                tool_call_id=m.tool_call_id,
                parent_call_id=m.parent_call_id,
                call_depth=int(m.call_depth or 0),
                metadata=m.metadata if isinstance(m.metadata, dict) else m.metadata,
                llm_params=m.llm_params if isinstance(m.llm_params, dict) else m.llm_params,
            )
        )
    return out


def _as_tool_call_dicts(tool_calls: Iterable[Any]) -> list[DbToolCall]:
    out: list[DbToolCall] = []
    for tc in tool_calls:
        # tc may be a ToolCallData (dataclass) or a dict (db adapter). Handle both.
        if isinstance(tc, dict):
            call_id = tc.get("call_id")
            tool_name = tc.get("tool_name")
            execution_type = tc.get("execution_type")
            input_data = tc.get("input_data")
            output_data = tc.get("output_data")
            error_info = tc.get("error_info")
            parent_call_id = tc.get("parent_call_id")
            root_call_id = tc.get("root_call_id")
            call_depth = tc.get("call_depth") or 0
            started_at = tc.get("started_at")
            completed_at = tc.get("completed_at")
            duration_ms = tc.get("duration_ms")
            status = tc.get("status")
            display_metadata = tc.get("display_metadata")
        else:
            call_id = tc.call_id
            tool_name = tc.tool_name
            execution_type = tc.execution_type.value if hasattr(tc.execution_type, "value") else tc.execution_type
            input_data = tc.input_data
            output_data = tc.output_data
            error_info = tc.error_info
            parent_call_id = tc.parent_call_id
            root_call_id = tc.root_call_id
            call_depth = tc.call_depth or 0
            started_at = tc.started_at.isoformat() if tc.started_at else None
            completed_at = tc.completed_at.isoformat() if tc.completed_at else None
            duration_ms = tc.duration_ms
            status = tc.status
            display_metadata = getattr(tc, "display_metadata", None)

        out.append(
            DbToolCall(
                call_id=str(call_id),
                tool_name=str(tool_name),
                execution_type=str(execution_type),
                input=input_data,
                output=output_data,
                error=error_info,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                call_depth=int(call_depth or 0),
                started_at=started_at,
                completed_at=completed_at,
                duration_ms=duration_ms,
                status=status,
                display_metadata=display_metadata,
            )
        )
    return out


def group_messages_frontend_policy(
    db_messages: list[DbMessage], tool_calls: list[DbToolCall]
) -> list[DbMessage]:
    """
    Port of agentflow-ui/src/utils/conversation_policy.ts::groupDbMessagesByVisibilityPolicy
    """
    tool_call_by_id: dict[str, DbToolCall] = {tc.call_id: tc for tc in tool_calls}

    def get_execution_root_id(m: DbMessage) -> str | None:
        meta_call_id = (m.metadata or {}).get("call_id") if isinstance(m.metadata, dict) else None
        if isinstance(meta_call_id, str) and meta_call_id:
            return meta_call_id

        first_ref_id = None
        if m.tool_calls and len(m.tool_calls) > 0:
            first_ref_id = (m.tool_calls[0] or {}).get("id")
        if isinstance(first_ref_id, str) and first_ref_id:
            tc = tool_call_by_id.get(first_ref_id)
            return tc.root_call_id or tc.parent_call_id or None
        return None

    grouped: list[DbMessage] = []
    skip: set[int] = set()

    for i in range(len(db_messages)):
        if i in skip:
            continue
        msg = db_messages[i]

        if msg.role in ("user", "system"):
            grouped.append(msg)
            continue

        if msg.role == "tool":
            continue

        if msg.role == "assistant" and (msg.call_depth > 0 or msg.parent_call_id or msg.tool_call_id):
            continue

        if msg.role == "assistant" and msg.tool_calls and len(msg.tool_calls) > 0:
            exec_root_id = get_execution_root_id(msg)
            final_response_content: str | None = None

            for j in range(i + 1, len(db_messages)):
                nxt = db_messages[j]
                if (
                    nxt.role == "assistant"
                    and (not nxt.tool_calls or len(nxt.tool_calls) == 0)
                    and exec_root_id
                    and get_execution_root_id(nxt) == exec_root_id
                ):
                    final_response_content = nxt.content
                    skip.add(j)
                    break
                if nxt.role == "user":
                    break

            merged_meta = msg.metadata if isinstance(msg.metadata, dict) else {}
            merged_meta = {
                **merged_meta,
                "_initial_thinking": None,
                "_final_response": final_response_content,
            }
            grouped.append(
                DbMessage(
                    **{
                        **msg.__dict__,
                        "content": final_response_content or "",
                        "metadata": merged_meta,
                    }
                )
            )
            continue

        if msg.role == "assistant":
            grouped.append(msg)

    return grouped


def group_messages_backend_ui_view(
    db_messages: list[DbMessage], tool_calls: list[DbToolCall]
) -> list[DbMessage]:
    """
    Port of app/endpoints/conversations.py::get_conversation_ui_view grouping behavior.
    """
    tool_call_by_id: dict[str, DbToolCall] = {tc.call_id: tc for tc in tool_calls}

    def get_execution_root_id(m: DbMessage) -> str | None:
        meta_call_id = (m.metadata or {}).get("call_id") if isinstance(m.metadata, dict) else None
        if isinstance(meta_call_id, str) and meta_call_id:
            return meta_call_id

        first_ref_id = None
        if m.tool_calls and len(m.tool_calls) > 0:
            first_ref_id = (m.tool_calls[0] or {}).get("id")
        if isinstance(first_ref_id, str) and first_ref_id in tool_call_by_id:
            tc = tool_call_by_id[first_ref_id]
            return tc.root_call_id or tc.parent_call_id or None
        return None

    grouped: list[DbMessage] = []
    skip_idxs: set[int] = set()

    for i in range(len(db_messages)):
        if i in skip_idxs:
            continue
        msg = db_messages[i]

        if msg.role in ("user", "system"):
            grouped.append(msg)
            continue
        if msg.role == "tool":
            continue
        if msg.role == "assistant" and (
            (msg.call_depth and msg.call_depth > 0) or msg.parent_call_id or msg.tool_call_id
        ):
            continue

        if msg.role == "assistant" and msg.tool_calls:
            exec_root_id = get_execution_root_id(msg)
            final_response_content = None
            for j in range(i + 1, len(db_messages)):
                nxt = db_messages[j]
                if (
                    nxt.role == "assistant"
                    and not nxt.tool_calls
                    and exec_root_id
                    and get_execution_root_id(nxt) == exec_root_id
                ):
                    final_response_content = nxt.content
                    skip_idxs.add(j)
                    break
                if nxt.role == "user":
                    break

            merged_meta = msg.metadata if isinstance(msg.metadata, dict) else {}
            merged_meta = {
                **merged_meta,
                "_initial_thinking": None,
                "_final_response": final_response_content,
            }
            grouped.append(
                DbMessage(
                    **{
                        **msg.__dict__,
                        "content": final_response_content or "",
                        "metadata": merged_meta,
                    }
                )
            )
            continue

        if msg.role == "assistant":
            grouped.append(msg)

    return grouped


def _print_raw(messages: list[DbMessage], tool_calls: list[DbToolCall]) -> None:
    print("\n=== RAW: messages (ordered by DB timestamp) ===")
    for idx, m in enumerate(messages):
        meta_call_id = None
        if isinstance(m.metadata, dict):
            meta_call_id = m.metadata.get("call_id")
        tc_count = len(m.tool_calls) if m.tool_calls else 0
        print(
            f"{idx:02d}  id={m.id} role={m.role} depth={m.call_depth} "
            f"parent={m.parent_call_id} tool_call_id={m.tool_call_id} "
            f"meta.call_id={meta_call_id} tool_calls={tc_count} ts={m.timestamp}"
        )

    print("\n=== RAW: tool_calls ===")
    for tc in tool_calls:
        print(
            f"call_id={tc.call_id} tool={tc.tool_name} exec_type={tc.execution_type} "
            f"root={tc.root_call_id} parent={tc.parent_call_id} depth={tc.call_depth} "
            f"status={tc.status} started_at={tc.started_at} completed_at={tc.completed_at}"
        )


def _print_grouped(label: str, grouped: list[DbMessage]) -> None:
    print(f"\n=== GROUPED ({label}) ===")
    for idx, m in enumerate(grouped):
        final_resp = None
        if isinstance(m.metadata, dict):
            final_resp = m.metadata.get("_final_response")
        print(
            f"{idx:02d}  id={m.id} role={m.role} content={m.content!r} "
            f"_final_response={final_resp!r}"
        )


def _summarize_duplication(grouped: list[DbMessage]) -> None:
    seen: dict[tuple[str, str], int] = {}
    for m in grouped:
        key = (m.role, m.content or "")
        seen[key] = seen.get(key, 0) + 1
    dups = [(k, c) for k, c in seen.items() if c > 1]
    if not dups:
        print("\nNo duplicate (role, content) pairs detected in grouped output.")
        return
    print("\nDuplicate (role, content) pairs detected in grouped output:")
    for (role, content), count in dups:
        print(f"- role={role} count={count} content={content!r}")


async def run(conversation_id: str, scenario: str, recreate: bool) -> None:
    if recreate:
        await reset_conversation(conversation_id)
        await create_repro_conversation(conversation_id, scenario=scenario)

    db = await get_database()
    messages = await db.get_conversation_messages(conversation_id, limit=1000, offset=0)
    tool_calls = await db.get_conversation_tool_calls(conversation_id, limit=1000, offset=0)

    msg_dicts = _as_message_dicts(messages)
    tc_dicts = _as_tool_call_dicts(tool_calls)

    _print_raw(msg_dicts, tc_dicts)

    grouped_frontend = group_messages_frontend_policy(msg_dicts, tc_dicts)
    grouped_backend = group_messages_backend_ui_view(msg_dicts, tc_dicts)

    _print_grouped("frontend_policy", grouped_frontend)
    _summarize_duplication(grouped_frontend)

    _print_grouped("backend_ui_view_policy", grouped_backend)
    _summarize_duplication(grouped_backend)

    # Compare grouped outputs (ids + content)
    a = [(m.id, m.role, m.content) for m in grouped_frontend]
    b = [(m.id, m.role, m.content) for m in grouped_backend]
    print("\n=== COMPARISON (frontend vs backend grouping) ===")
    if a == b:
        print("Grouped outputs match exactly.")
    else:
        print("Grouped outputs differ.")
        print(f"- frontend_count={len(a)} backend_count={len(b)}")
        print("- frontend_ids:", [x[0] for x in a])
        print("- backend_ids:", [x[0] for x in b])


def main() -> None:
    parser = argparse.ArgumentParser(description="Debug conversation reconstruction from Postgres.")
    parser.add_argument("--conversation-id", default=CONVERSATION_ID)
    parser.add_argument(
        "--scenario",
        choices=[Scenario.CLEAN, Scenario.MULTIPLE_FINAL, Scenario.MISSING_FINAL_CALL_ID],
        default=Scenario.MULTIPLE_FINAL,
        help="Which duplication scenario to create.",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="Delete and recreate the conversation before reading.",
    )
    args = parser.parse_args()

    asyncio.run(run(args.conversation_id, args.scenario, args.recreate))


if __name__ == "__main__":
    main()

