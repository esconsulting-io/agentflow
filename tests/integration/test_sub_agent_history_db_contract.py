"""
Real DB contract tests for scoped sub-agent history retrieval.

These tests exercise PostgreSQL-backed query behavior without mocks.
"""

from datetime import timedelta
import os
from uuid import uuid4

import pytest

from agentflow_core.context.tool_context import clear_context, set_tenant_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import get_sub_agent_scoped_history_cached
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [pytest.mark.usefixtures("requires_database", "fresh_database_instance"), pytest.mark.integration]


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


async def test_get_sub_agent_history_parts_filters_by_agent_and_before_seq():
    db = await get_database()
    base_ts = utc_now_aware()

    conv = await ConversationService.create_conversation(
        title="Sub-agent history contract test",
    )
    conversation_id = conv.id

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
            await insert_historical_conversation_parts(part)

        # before current invocation: include only prior Tasks invocations
        history = await ConversationCallStore(db).get_sub_agent_history_parts(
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
        first_only = await ConversationCallStore(db).get_sub_agent_history_parts(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=120,
        )
        assert [p.seq for p in first_only] == [101, 102]

        # before first Tasks invocation: no prior scoped history
        none = await ConversationCallStore(db).get_sub_agent_history_parts(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=100,
        )
        assert none == []
    finally:
        await ConversationService.delete_conversation(conversation_id)


async def _start_invocation(
    *,
    conversation_id: str,
    tool_name: str,
    call_id: str,
    request_seq: int,
    task: str,
    status: str = "running",
) -> None:
    """Seed pre-protocol invocation history for database readers, not live dispatch."""
    started_at = utc_now_aware()
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=build_execution_part_id(conversation_id, call_id),
            conversation_id=conversation_id,
            tool_name=tool_name,
            part_type="sub_agent_request",
            call_id=call_id,
            parent_call_id="root_parent",
            root_call_id="root_parent",
            seq=request_seq,
            input_data={"message": task},
            status=status,
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"dq_{uuid4().hex}",
            conversation_id=conversation_id,
            part_type="user",
            parent_call_id=call_id,
            root_call_id="root_parent",
            content=task,
            seq=request_seq + 1,
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"seg_{uuid4().hex}",
            conversation_id=conversation_id,
            part_type="agent_text",
            call_id=call_id,
            parent_call_id=call_id,
            root_call_id="root_parent",
            content=f"working on: {task}",
            seq=request_seq + 2,
            started_at=started_at,
        ),
    )


async def _finish_invocation(*, conversation_id: str, call_id: str, status: str, response_seq: int) -> None:
    """Advance the same legacy business snapshot so the real scoped reader sees its changed finished set."""
    db = await get_database()
    request_id = build_execution_part_id(conversation_id, call_id)
    async with db.async_session_factory() as session, session.begin():
        request = await session.get(ConversationPart, request_id)
        assert request is not None
        request.status = status
        request.completed_at = utc_now_aware()
        response = ConversationPartData(
            id=build_execution_response_part_id(request_id),
            conversation_id=conversation_id,
            part_type="sub_agent_response",
            call_id=call_id,
            parent_call_id=request.parent_call_id,
            root_call_id=request.root_call_id,
            tool_name=request.tool_name,
            output_data={"result": f"{status}: {call_id}"},
            status=status,
            seq=response_seq,
            started_at=request.started_at,
            completed_at=request.completed_at,
        )
        session.add(ConversationPart(**response.model_dump()))


def _contents(parts: list[ConversationPartData]) -> list[str | None]:
    return [part.content for part in parts]


async def test_running_same_named_invocations_are_not_prior_memory():
    """A queued or running same-named sibling contributes nothing to prior memory."""
    db = await get_database()
    conv = await ConversationService.create_conversation(title="Running sibling exclusion")
    conversation_id = conv.id
    try:
        await _start_invocation(
            conversation_id=conversation_id,
            tool_name="ResearchAgent",
            call_id="call_queued",
            request_seq=100,
            task="queued task",
            status="queued",
        )
        await _start_invocation(
            conversation_id=conversation_id,
            tool_name="ResearchAgent",
            call_id="call_running",
            request_seq=200,
            task="running task",
        )

        assert (
            await ConversationCallStore(db).get_sub_agent_history_parts(
                conversation_id, "ResearchAgent", before_seq=1000
            )
            == []
        )
        assert (
            await ConversationCallStore(db).get_finished_sub_agent_invocation_call_ids(
                conversation_id, "ResearchAgent", 1000
            )
            == []
        )
    finally:
        await ConversationService.delete_conversation(conversation_id)


async def test_completed_failed_and_cancelled_invocations_are_prior_memory():
    """Every finished invocation, whatever its outcome, stays in prior memory."""
    db = await get_database()
    conv = await ConversationService.create_conversation(title="Finished invocation inclusion")
    conversation_id = conv.id
    try:
        for index, status in enumerate(("completed", "failed", "cancelled")):
            request_seq = 100 * (index + 1)
            await _start_invocation(
                conversation_id=conversation_id,
                tool_name="ResearchAgent",
                call_id=f"call_{status}",
                request_seq=request_seq,
                task=f"{status} task",
            )
            await _finish_invocation(
                conversation_id=conversation_id, call_id=f"call_{status}", status=status, response_seq=request_seq + 50
            )
        await _start_invocation(
            conversation_id=conversation_id,
            tool_name="ResearchAgent",
            call_id="call_still_running",
            request_seq=400,
            task="still running task",
        )

        history = await ConversationCallStore(db).get_sub_agent_history_parts(
            conversation_id, "ResearchAgent", before_seq=1000
        )
        assert _contents(history) == [
            "completed task",
            "working on: completed task",
            "failed task",
            "working on: failed task",
            "cancelled task",
            "working on: cancelled task",
        ]
        assert await ConversationCallStore(db).get_finished_sub_agent_invocation_call_ids(
            conversation_id, "ResearchAgent", 1000
        ) == [
            "call_cancelled",
            "call_completed",
            "call_failed",
        ]
    finally:
        await ConversationService.delete_conversation(conversation_id)


async def test_sibling_finishing_after_cache_fill_appears_on_next_read():
    """A sibling that finishes after the scoped-history cache fill joins the next read.

    The sibling's parts sit below the cached snapshot's max seq, so an
    incremental read from that seq would skip them; the changed finished set
    forces a full rebuild instead.
    """
    set_tenant_context(os.environ["TENANT"])
    conv = await ConversationService.create_conversation(title="Sibling finishes after cache fill")
    conversation_id = conv.id
    try:
        await _start_invocation(
            conversation_id=conversation_id,
            tool_name="ResearchAgent",
            call_id="call_slow_sibling",
            request_seq=100,
            task="slow sibling task",
        )
        await _start_invocation(
            conversation_id=conversation_id,
            tool_name="ResearchAgent",
            call_id="call_fast",
            request_seq=200,
            task="fast task",
        )
        await _finish_invocation(
            conversation_id=conversation_id, call_id="call_fast", status="completed", response_seq=250
        )

        first_read = await get_sub_agent_scoped_history_cached(conversation_id, "ResearchAgent", before_seq=300)
        first_text = " ".join(str(message.get("content") or "") for message in first_read)
        assert "fast task" in first_text
        assert "slow sibling task" not in first_text

        await _finish_invocation(
            conversation_id=conversation_id, call_id="call_slow_sibling", status="completed", response_seq=260
        )

        second_read = await get_sub_agent_scoped_history_cached(conversation_id, "ResearchAgent", before_seq=400)
        second_text = " ".join(str(message.get("content") or "") for message in second_read)
        assert "slow sibling task" in second_text
        assert "fast task" in second_text
        assert second_text.index("slow sibling task") < second_text.index("fast task")
    finally:
        await ConversationService.delete_conversation(conversation_id)
        clear_context()
