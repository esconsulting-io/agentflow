"""Readers waiting on a conversation wake as soon as the outbox commits a part, and not before (ES-1191)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core import outbox_service
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    build_execution_response_part_id,
)
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers import outbox_handlers
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.root_turn import running_root_turn

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture(
    params=[
        HANDLER_COMPLETE_EXECUTION_PART,
        HANDLER_RECORD_AGENT_TEXT_SEGMENT,
        HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    ]
)
async def queued_part(request, processing_tenant: str) -> AsyncIterator[SimpleNamespace]:
    """One part that only the outbox has: its handler, its row, and the id it is stored under."""
    async with running_root_turn(canonical_test_user_id("outbox-wake")) as writer:
        call_id = f"call_{uuid4().hex}"
        if request.param == HANDLER_COMPLETE_EXECUTION_PART:
            started = await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=writer.conversation_id,
                tool_name="wake_probe",
                part_type="tool_request",
                input_data={},
                parent_call_id=writer.call_id,
                root_call_id=writer.call_id,
                seq=1,
            )
            part_id = build_execution_response_part_id(started.id)
            payload = {"part_id": started.id, "output_data": {"ok": True}, "status": "completed"}
        else:
            part_id = f"part_{uuid4().hex}"
            payload = {
                "conversation_id": writer.conversation_id,
                "call_id": writer.call_id,
                "root_call_id": writer.call_id,
                "part_id": part_id,
                "content": "Written by the outbox",
                "seq": 1,
            }
        row_id = await enqueue_outbox(request.param, payload, apply_inline=False)
        yield SimpleNamespace(
            conversation_id=writer.conversation_id, handler=request.param, row_id=row_id, part_id=part_id
        )


async def _committed(queued: SimpleNamespace) -> tuple[bool, int | None]:
    """Whether another connection sees the part, and the attempts of its outbox row (``None`` once deleted)."""
    async with (await get_database()).async_session_factory() as session:
        part = await session.scalar(
            sa.text("SELECT count(*) FROM conversation_parts WHERE id = :id"), {"id": queued.part_id}
        )
        attempts = await session.scalar(
            sa.text("SELECT attempts FROM persistence_outbox WHERE id = CAST(:id AS uuid)"), {"id": queued.row_id}
        )
    return bool(part), attempts


@pytest.fixture
def wakes(queued_part: SimpleNamespace, monkeypatch) -> list:
    """Each wake the outbox sends: the conversations it names, and what a reader it wakes would find."""
    sent: list = []
    send = outbox_handlers.notify_conversation_streams_changed

    async def record(conversation_ids, **kwargs) -> None:
        sent.append((list(conversation_ids), await _committed(queued_part)))
        await send(conversation_ids, **kwargs)

    monkeypatch.setattr(outbox_handlers, "notify_conversation_streams_changed", record)
    return sent


async def test_a_committed_part_wakes_its_readers_once(queued_part: SimpleNamespace, wakes: list) -> None:
    """Fails when the wake is missing, repeated, or sent before another connection can read the part."""
    cursor = await capture_conversation_stream_wake_cursor(queued_part.conversation_id)

    assert await drain_outbox(limit=5) == 1

    assert await wait_for_conversation_stream_change(cursor, timeout_seconds=10)
    await drain_background_tasks()
    assert wakes == [([queued_part.conversation_id], (True, None))]


@pytest.mark.parametrize("failure", ["handler", "commit"])
async def test_a_rolled_back_part_wakes_nobody(
    queued_part: SimpleNamespace, wakes: list, monkeypatch, failure: str
) -> None:
    """Fails when the wake goes out from inside the transaction, or after a commit that did not happen."""
    if failure == "handler":
        write = outbox_service._handlers[queued_part.handler]

        async def write_then_fail(payload, *, session):
            await write(payload, session=session)
            raise RuntimeError("failed after the write")

        monkeypatch.setitem(outbox_service._handlers, queued_part.handler, write_then_fail)
    else:
        commit = AsyncSession.commit

        async def refuse_the_part(session: AsyncSession) -> None:
            if await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE id = :id"), {"id": queued_part.part_id}
            ):
                raise ConnectionError("commit was refused")
            await commit(session)

        monkeypatch.setattr(AsyncSession, "commit", refuse_the_part)

    assert await drain_outbox(limit=5) == 0

    await drain_background_tasks()
    assert await _committed(queued_part) == (False, 1 if failure == "handler" else 0)
    assert wakes == []


async def test_a_failed_wake_leaves_the_write_applied(queued_part: SimpleNamespace, monkeypatch) -> None:
    """Fails when a wake error fails, retries or parks the write it follows."""
    attempted = []

    async def refuse(conversation_ids, **_kwargs) -> None:
        attempted.append(list(conversation_ids))
        raise ConnectionError("wake is unavailable")

    monkeypatch.setattr(outbox_handlers, "notify_conversation_streams_changed", refuse)

    assert await drain_outbox(limit=5) == 1

    await drain_background_tasks()
    assert attempted == [[queued_part.conversation_id]]
    assert await _committed(queued_part) == (True, None)
    assert await drain_outbox(limit=5) == 0
