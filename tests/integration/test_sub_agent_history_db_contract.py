"""
Real DB contract tests for scoped sub-agent history retrieval.

These tests exercise PostgreSQL-backed query behavior without mocks.
"""

from datetime import timedelta
import os
import uuid

import pytest

from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.sub_agents,
]


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    # Integration tests run with function-scoped event loops. Ensure cached
    # tenant DB instances are not reused across loops.
    await close_database()
    yield


def _make_part(
    *,
    conversation_id: str,
    part_id: str,
    part_type: str,
    seq: int,
    base_ts,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        tool_name=tool_name,
        status=status,
        started_at=base_ts + timedelta(milliseconds=seq),
    )


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_get_sub_agent_history_parts_filters_by_agent_and_before_seq():
    db = await get_database()
    conversation_id = f"test-sub-agent-history-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="Sub-agent history contract test",
    )

    try:
        parts = [
            # Prior Tasks invocation #1
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_1",
                part_type="sub_agent_request",
                seq=100,
                call_id="call_tasks_1",
                parent_call_id="root_agent_1",
                tool_name="TasksAgent",
                status="completed",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_1_user",
                part_type="user",
                seq=101,
                parent_call_id="call_tasks_1",
                content="create task one",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_1_agent",
                part_type="agent_text",
                seq=102,
                parent_call_id="call_tasks_1",
                call_id="call_tasks_1",
                content="task one created",
                base_ts=base_ts,
            ),
            # Unrelated sub-agent invocation
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_emails_1",
                part_type="sub_agent_request",
                seq=110,
                call_id="call_emails_1",
                parent_call_id="root_agent_1",
                tool_name="EmailsAgent",
                status="completed",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_emails_1_user",
                part_type="user",
                seq=111,
                parent_call_id="call_emails_1",
                content="find unread emails",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_emails_1_agent",
                part_type="agent_text",
                seq=112,
                parent_call_id="call_emails_1",
                call_id="call_emails_1",
                content="found 3 unread",
                base_ts=base_ts,
            ),
            # Prior Tasks invocation #2
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_2",
                part_type="sub_agent_request",
                seq=120,
                call_id="call_tasks_2",
                parent_call_id="root_agent_2",
                tool_name="TasksAgent",
                status="completed",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_2_user",
                part_type="user",
                seq=121,
                parent_call_id="call_tasks_2",
                content="create task two",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_2_agent",
                part_type="agent_text",
                seq=122,
                parent_call_id="call_tasks_2",
                call_id="call_tasks_2",
                content="task two created",
                base_ts=base_ts,
            ),
            # Current Tasks invocation boundary (must be excluded for before_seq=130)
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_current",
                part_type="sub_agent_request",
                seq=130,
                call_id="call_tasks_current",
                parent_call_id="root_agent_3",
                tool_name="TasksAgent",
                status="running",
                base_ts=base_ts,
            ),
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa_tasks_current_user",
                part_type="user",
                seq=131,
                parent_call_id="call_tasks_current",
                content="create task three",
                base_ts=base_ts,
            ),
        ]

        for part in parts:
            await db.create_conversation_part(part)

        # before current invocation: include only prior Tasks invocations
        history = await db.get_sub_agent_history_parts(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=130,
        )
        assert [p.seq for p in history] == [101, 102, 121, 122]
        assert [p.content for p in history] == [
            "create task one",
            "task one created",
            "create task two",
            "task two created",
        ]
        assert all(p.parent_call_id in {"call_tasks_1", "call_tasks_2"} for p in history)

        # before second Tasks invocation: only first invocation history should remain
        first_only = await db.get_sub_agent_history_parts(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=120,
        )
        assert [p.seq for p in first_only] == [101, 102]

        # before first Tasks invocation: no prior scoped history
        none = await db.get_sub_agent_history_parts(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=100,
        )
        assert none == []
    finally:
        await ConversationService.delete_conversation(conversation_id)
