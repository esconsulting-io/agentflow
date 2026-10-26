"""Protect timeline contents and pool capacity as lane histories grow."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text
from sqlalchemy.exc import SQLAlchemyError

from framework.database.connection import get_database
from framework.database.migration_models import (
    Attachment,
    Conversation,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ExecutionMetric,
)
from framework.services.trace_phase_payloads import encode_trace_phase_payload

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("count", [1, 40])
async def test_timeline_preserves_filtered_data_with_one_lease_and_decodes_after_release(
    processing_tenant,
    monkeypatch,
    count,
):
    db = await get_database()
    conversation_id, other_id, user_id = [uuid4().hex for _ in range(3)]
    now = datetime(2026, 1, 1)
    parts = [uuid4().hex for _ in range(count)]
    phase_id = uuid4().hex
    payload = {"input_data": {"prompt": "x" * 20000}, "output_data": {"answer": "Diagnostic output"}}
    encoded = encode_trace_phase_payload(payload)
    async with db.async_session_factory() as session:
        session.add_all([Conversation(id=conversation_id), Conversation(id=other_id)])
        await session.flush()
        session.add_all(
            [
                *[
                    ConversationPart(
                        id=ident,
                        conversation_id=conversation_id,
                        part_type="agent_text",
                        seq=index,
                        started_at=now + timedelta(seconds=index),
                        content=str(index),
                    )
                    for index, ident in enumerate(parts)
                ],
                ConversationPart(
                    id=phase_id,
                    conversation_id=conversation_id,
                    part_type="phase_response",
                    seq=count,
                    started_at=now,
                    input_data={"stub": True},
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=count + 1,
                    started_at=now,
                    content="Replaced",
                    replaced_at=now,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=other_id,
                    part_type="agent_text",
                    seq=0,
                    started_at=now,
                    content="Other conversation",
                ),
                *[
                    ConversationMarker(
                        id=uuid4().hex,
                        conversation_id=conversation_id,
                        user_id=user_id if i % 2 else None,
                        kind="needs_review",
                        state="active",
                        updated_at=now + timedelta(seconds=i),
                    )
                    for i in range(201)
                ],
                ConversationMarker(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    user_id="other-user",
                    kind="needs_reply",
                    state="active",
                ),
                ConversationMarker(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    kind="needs_reply",
                    state="resolved",
                ),
                *[
                    ConversationRun(
                        id=uuid4().hex,
                        conversation_id=conversation_id,
                        message_id=ident,
                        status="failed" if i % 2 else "completed",
                        started_at=now,
                        updated_at=now + timedelta(seconds=i),
                        extra_metadata={"review": i},
                    )
                    for i, ident in enumerate(parts)
                ],
                ExecutionMetric(
                    id=uuid4().hex,
                    call_id="call",
                    conversation_id=conversation_id,
                    execution_type="agent",
                    timestamp=now,
                    success=True,
                ),
                Attachment(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    filename="Fixture.pdf",
                    file_type="pdf",
                    file_size=10,
                    file_path="fixture.pdf",
                    uploaded_at=now,
                ),
            ]
        )
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO agent_lab_trace_phase_blobs(hash,content,byte_size) "
                "VALUES(:hash,:content,:size) ON CONFLICT DO NOTHING"
            ),
            {"hash": encoded.content_hash, "content": encoded.compressed_content, "size": encoded.byte_size},
        )
        await session.execute(
            text("INSERT INTO agent_lab_trace_phase_payloads(part_id,content_hash) VALUES(:id,:hash)"),
            {"id": phase_id, "hash": encoded.content_hash},
        )
        await session.commit()
    try:
        expected = (
            await db.get_conversation_metrics(conversation_id),
            await db.get_conversation_attachments(conversation_id),
            await db.get_conversation_parts(conversation_id),
            await db.list_conversation_markers(conversation_id, user_id=user_id, state="active", limit=None),
            await db.list_conversation_runs(conversation_id, limit=3),
        )
        engine = db.engine.sync_engine
        counts = {"sql": 0, "checkouts": 0}

        def query(*args):
            counts["sql"] += 1

        def checkout(*args):
            counts["checkouts"] += 1

        original = db._decode_trace_phase_payload_rows

        def decode(parts, rows):
            assert engine.pool.checkedout() == 0, "Decoding must not occupy a pool slot"
            return original(parts, rows)

        monkeypatch.setattr(db, "_decode_trace_phase_payload_rows", decode)
        event.listen(engine, "after_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        try:
            actual = await db.get_conversation_timeline_data(conversation_id, user_id=user_id, run_limit=3)
        finally:
            event.remove(engine, "after_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
        assert (actual.metrics, actual.attachments, actual.parts, actual.markers, actual.runs) == expected
        assert len(actual.parts) == count + 1
        assert actual.parts[-1].input_data == payload["input_data"]
        assert len(actual.markers) == 201
        assert len(actual.runs) == min(count, 3)
        assert counts == {"sql": 6, "checkouts": 1}
        assert engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_([conversation_id, other_id])))
            await session.commit()


@pytest.mark.parametrize("failure", [SQLAlchemyError, asyncio.CancelledError])
async def test_timeline_returns_lease_on_query_failure_or_cancellation(processing_tenant, failure):
    db = await get_database()
    engine = db.engine.sync_engine

    def fail(*args):
        raise failure("Interrupted timeline read")

    event.listen(engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(failure, match="Interrupted timeline read"):
            await db.get_conversation_timeline_data(uuid4().hex, user_id="fixture", run_limit=3)
    finally:
        event.remove(engine, "after_cursor_execute", fail)
    assert engine.pool.checkedout() == 0
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT 1")) == 1


async def test_timeline_keeps_lightweight_parts_when_diagnostic_payload_lookup_fails(processing_tenant):
    db = await get_database()
    conversation_id, part_id = uuid4().hex, uuid4().hex
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id))
        await session.flush()
        session.add(
            ConversationPart(
                id=part_id,
                conversation_id=conversation_id,
                part_type="phase_response",
                seq=0,
                input_data={"stub": True},
            )
        )
        # The disposable database owns this schema; restore even when the read fails.
        await session.execute(text("ALTER TABLE agent_lab_trace_phase_payloads RENAME TO timeline_test_payloads"))
        await session.commit()
    try:
        actual = await db.get_conversation_timeline_data(conversation_id, user_id="fixture", run_limit=3)
        assert [part.id for part in actual.parts] == [part_id]
        assert actual.parts[0].input_data == {"stub": True}
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("ALTER TABLE timeline_test_payloads RENAME TO agent_lab_trace_phase_payloads"))
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()
