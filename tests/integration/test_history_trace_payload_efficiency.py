"""LLM replay retains every cursor row without loading unused diagnostic blobs."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, text, update

from agentflow_core.config import settings as config_settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.migration_models import (
    AgentLabTracePhaseBlob,
    AgentLabTracePhasePayload,
    Conversation,
    ConversationPart,
)
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.observability.trace_payloads import encode_trace_phase_payload
from agentflow_core.stored_tool_results import tool_result_storage_metadata, tool_result_to_storage
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tool_results.result_bounding import (
    count_tool_message_tokens,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def traced_conversation(owned_agent_runtime, monkeypatch):
    db = await get_database()
    tenant_token = current_tenant_id.set(resolved_tenant_name())
    conversation_id = f"history-trace-{uuid4().hex}"
    hashes = []
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None)
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                structural_version=1,
                append_seq=2,
                owner_user_id=owned_agent_runtime.identity.user_id,
                agent_id=owned_agent_runtime.identity.agent_id,
            )
        )
        await session.flush()
        session.add_all(
            [
                ConversationPart(
                    id=f"{conversation_id}-user",
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=1,
                    content="Explain socket reuse",
                    started_at=datetime(2026, 10, 4),
                ),
                ConversationPart(
                    id=f"{conversation_id}-text",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=2,
                    content="Reuse a returned pool connection.",
                    call_id=f"{conversation_id}-root",
                    started_at=datetime(2026, 10, 4),
                ),
            ]
        )
        await session.commit()

    async def append_phase(seq):
        part_id = f"{conversation_id}-phase-{seq}"
        payload = {"input_data": {"diagnostic": conversation_id + ("x" * 16384), "seq": seq}}
        encoded = encode_trace_phase_payload(payload)
        hashes.append(encoded.content_hash)
        async with db.async_session_factory() as session:
            session.add(
                ConversationPart(
                    id=part_id,
                    conversation_id=conversation_id,
                    part_type="phase_request",
                    seq=seq,
                    input_data=None,
                    call_id=part_id,
                    started_at=datetime(2026, 10, 4),
                )
            )
            session.add(
                AgentLabTracePhaseBlob(
                    hash=encoded.content_hash, content=encoded.compressed_content, byte_size=encoded.byte_size
                )
            )
            await session.flush()
            session.add(AgentLabTracePhasePayload(part_id=part_id, content_hash=encoded.content_hash))
            await session.execute(update(Conversation).where(Conversation.id == conversation_id).values(append_seq=seq))
            await session.commit()
        return payload

    history_rebuilder.clear_history_cache_for_testing()
    try:
        yield db, conversation_id, append_phase
    finally:
        current_tenant_id.reset(tenant_token)
        await drain_background_tasks(timeout=5)
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            if hashes:
                await session.execute(delete(AgentLabTracePhaseBlob).where(AgentLabTracePhaseBlob.hash.in_(hashes)))
            await session.commit()
        history_rebuilder.clear_history_cache_for_testing()


@pytest.mark.parametrize("phase_count", [1, 50])
async def test_replay_avoids_blob_io_but_default_trace_reader_preserves_payload(traced_conversation, phase_count):
    db, conversation_id, append_phase = traced_conversation
    for seq in range(3, phase_count + 3):
        expected_payload = await append_phase(seq)
    statements = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    try:
        history = await history_rebuilder.rebuild(
            conversation_id, conversation=SimpleNamespace(structural_version=1, append_seq=phase_count + 2)
        )
        assert [(message["role"], message["content"]) for message in history] == [
            (
                "user",
                '<turn_context>\n<sent_at utc="2026-10-04T00:00:00+00:00"/>\n</turn_context>\n\nExplain socket reuse',
            ),
            ("assistant", "Reuse a returned pool connection."),
        ]
        assert len(statements) == 1
        assert "agent_lab_trace_phase_blobs" not in statements[0]
        assert db.engine.sync_engine.pool.checkedout() == 0
        statements.clear()
        parts = await ConversationService.get_conversation_parts(conversation_id)
        assert len(statements) == 2
        assert parts[-1].input_data == expected_payload["input_data"]
        assert [part.seq for part in parts] == list(range(1, phase_count + 3))
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)


async def test_trace_only_append_advances_cache_cursor_without_full_rebuild(traced_conversation):
    db, conversation_id, append_phase = traced_conversation
    await append_phase(3)
    first = await history_rebuilder.rebuild(
        conversation_id, conversation=SimpleNamespace(structural_version=1, append_seq=3)
    )
    await append_phase(4)
    statements = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    try:
        second = await history_rebuilder.rebuild(
            conversation_id, conversation=SimpleNamespace(structural_version=1, append_seq=4)
        )
        assert second == first
        assert len(statements) == 1
        assert "agent_lab_trace_phase_blobs" not in statements[0]
        snapshot = await history_rebuilder._history_cache.get(history_rebuilder._cache_key(conversation_id))
        assert snapshot["max_seq"] == 4
        assert snapshot["append_seq"] == 4
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("large_array", [False, True], ids=["object", "oversized-json-array"])
async def test_late_tool_response_full_rebuild_keeps_pair_without_trace_blob_reads(
    traced_conversation, large_array, owned_agent_runtime
):
    db, conversation_id, append_phase = traced_conversation
    await append_phase(3)
    call_id = f"{conversation_id}-tool"
    output = [{"result": "authoritative" * 50_000}] if large_array else {"result": "authoritative"}
    async with db.async_session_factory() as session:
        session.add(
            ConversationPart(
                id=call_id,
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=4,
                call_id=call_id,
                parent_call_id=f"{conversation_id}-root",
                root_call_id=f"{conversation_id}-root",
                tool_name="read_fixture",
                input_data={"key": "fixture"},
                status="running",
                started_at=datetime(2026, 10, 4),
            )
        )
        await session.commit()
    await history_rebuilder.rebuild(conversation_id, conversation=SimpleNamespace(structural_version=1, append_seq=4))
    await append_phase(5)
    async with db.async_session_factory() as session:
        session.add(
            ConversationPart(
                id=f"{call_id}-response",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=6,
                call_id=call_id,
                parent_call_id=f"{conversation_id}-root",
                root_call_id=f"{conversation_id}-root",
                tool_name="read_fixture",
                output_data=tool_result_to_storage(output),
                extra_metadata=tool_result_storage_metadata(output),
                status="completed",
                started_at=datetime(2026, 10, 4),
            )
        )
        await session.commit()
    statements = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    try:
        history = await history_rebuilder.rebuild(
            conversation_id, conversation=SimpleNamespace(structural_version=1, append_seq=6)
        )
        tool_messages = [message for message in history if message["role"] == "tool"]
        assert len(tool_messages) == 1
        assert tool_messages[0]["tool_call_id"] == call_id
        if not large_array:
            assert json.loads(tool_messages[0]["content"]) == output
        assert len(statements) == 2
        assert all("agent_lab_trace_phase_blobs" not in statement for statement in statements)
        assert db.engine.sync_engine.pool.checkedout() == 0
        if large_array:
            assert isinstance(json.loads(tool_messages[0]["content"])["preview"], list)
            model = "anthropic/claude-sonnet-4-5"
            budget = tool_result_budget_tokens(model)
            [fitted] = fit_tool_messages_to_model(tool_messages, model=model)
            assert count_tool_message_tokens(fitted, model=model) <= budget
            assert json.loads(fitted["content"])["retrieval"]["cache_id"] == call_id
            runtime = build_tool_runtime_context(
                call_id="late-replay-page",
                conversation_id=conversation_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tenant_id=owned_agent_runtime.identity.tenant_id,
                user_id=owned_agent_runtime.identity.user_id,
                agent_id=owned_agent_runtime.identity.agent_id,
                result_model=model,
                result_budget_tokens=budget,
            )
            chunks = []
            cursor = 0
            while cursor is not None:
                page = await get_cached_result(call_id, path="[0].result", start_char=cursor, runtime=runtime)
                chunks.append(page["text"])
                following = page["next_start_char"]
                assert following is None or following > cursor
                cursor = following
            assert "".join(chunks) == output[0]["result"]
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("cancel_active", [False, True])
async def test_trace_burst_queues_before_leases_and_drains_after_cancellation(traced_conversation, cancel_active):
    db, conversation_id, _ = traced_conversation
    original_factory = db.async_session_factory
    entered = asyncio.Event()
    entries = 0

    @asynccontextmanager
    async def observed_factory():
        nonlocal entries
        entries += 1
        entered.set()
        async with original_factory() as session:
            yield session

    async def write_phase(index):
        return await ExecutionService.record_trace_phase(
            conversation_id=conversation_id,
            call_id=f"trace-burst-{index}",
            parent_call_id=None,
            root_call_id=None,
            phase_name="burst",
            label="Burst",
            seq=100 + index * 2,
            started_at=datetime(2026, 11, 28),
            completed_at=datetime(2026, 11, 28, 0, 0, 1),
            input_data={"index": index},
            output_data={"complete": True},
        )

    tasks = []
    try:
        async with original_factory() as blocker:
            await blocker.execute(
                text("SELECT id FROM conversations WHERE id = :id FOR UPDATE"), {"id": conversation_id}
            )
            db.async_session_factory = observed_factory
            tasks = [asyncio.create_task(write_phase(index)) for index in range(8)]
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.sleep(0)
            assert entries == 1
            async with original_factory() as foreground:
                assert await foreground.scalar(text("SELECT 1")) == 1
            cancelled = 0 if cancel_active else 7
            tasks[cancelled].cancel()
            # Release the deliberately held database row before awaiting driver cleanup.
            await blocker.rollback()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(tasks[cancelled], 5)
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 15)
        assert sum(isinstance(result, asyncio.CancelledError) for result in results) == 1
        assert all(not isinstance(result, BaseException) for index, result in enumerate(results) if index != cancelled)
        async with original_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(ConversationPart).where(
                            ConversationPart.conversation_id == conversation_id,
                            ConversationPart.part_type.in_(["phase_request", "phase_response"]),
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 14
        assert {row.call_id for row in rows} == {f"trace-burst-{index}" for index in range(8) if index != cancelled}
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        db.async_session_factory = original_factory
