"""Recovery must transfer changed durable rows, including edits to old turns."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete

from agentflow_core._migration_imports import migration_imports
from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints import (
    conversation_stream_projection as stream_projection,
    conversation_streams,
    conversation_views,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database import conversation_part_queries, conversation_run_store
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_recovery import ConversationStreamStore, get_conversation_recovery_source
from agentflow_core.database.migration_models import Conversation, ConversationPart, ConversationRun
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def recovery_wake_redis(monkeypatch):
    import os

    from agentflow_core.config import settings
    from agentflow_core.utils import redis_pool

    monkeypatch.setattr(
        settings.settings,
        "REDIS_URL",
        os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15"),
    )
    redis_pool.reset_shared_redis()


async def test_recovery_old_turn_edit_reads_only_changed_bodies(processing_tenant, monkeypatch):
    owner = canonical_test_user_id("incremental-recovery")
    row = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    part_ids = [uuid4().hex for _ in range(200)]
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            ConversationPart(id=part_id, conversation_id=row.id, part_type="user", seq=index, content="x" * 3072)
            for index, part_id in enumerate(part_ids)
        )
        session.add(
            ConversationPart(
                id=uuid4().hex,
                conversation_id=row.id,
                part_type="tool_request",
                seq=201,
                call_id=uuid4().hex,
                tool_name="read",
                status="running",
            )
        )
    read_rows = []
    read_bytes = []
    original = ConversationPartReadStore.get_conversation_parts

    async def counted_parts(*args, **kwargs):
        parts = await original(*args, **kwargs)
        read_rows.append(len(parts))
        read_bytes.append(sum(len((part.content or "").encode()) for part in parts))
        return parts

    monkeypatch.setattr(ConversationPartReadStore, "get_conversation_parts", counted_parts)
    snapshot = await conversation_streams._build_conversation_stream_snapshot(row.id, owner)
    read_rows.clear()
    read_bytes.clear()
    polls = 0

    async def change_old_turn(*_args, **_kwargs):
        nonlocal polls
        polls += 1
        if polls == 1:
            assert await ConversationPartStore(db).update_conversation_part(
                part_ids[0], {"content": "Corrected old turn"}
            )
        elif polls > 2:
            pytest.fail("Committed old-turn edit was not emitted")

    monkeypatch.setattr(conversation_streams, "wait_for_conversation_stream_change", change_old_turn)
    stream = conversation_streams._conversation_stream_events(
        row.id, owner, tenant_id=processing_tenant, poll_interval=0.01, initial_snapshot=snapshot
    )
    try:
        async with asyncio.timeout(10):
            initial = await anext(stream)
            assert initial["type"] == "conversation_snapshot"
            assert "_recovery_source" not in initial["content"] and "_parts" not in initial["content"]
            update = await anext(stream)
        assert update["type"] == "conversation_update"
        assert update["content"]["delta"]["messages"][0]["content"] == "Corrected old turn"
        assert sum(read_rows) == 1, (read_rows, read_bytes)
        assert sum(read_bytes) == len("Corrected old turn")
    finally:
        await stream.aclose()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == row.id))


async def test_recovery_tracks_reverse_commit_savepoints_and_tombstones(processing_tenant):
    from datetime import datetime

    from sqlalchemy import select, text, update

    from agentflow_core.database.migration_models import ConversationRecoveryChange, ExecutionMetric

    owner = canonical_test_user_id("recovery-commit-order")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    first, second, metric_id = (uuid4().hex for _ in range(3))
    try:
        async with db.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    ConversationPart(
                        id=first, conversation_id=conversation.id, part_type="user", seq=1, content="first"
                    ),
                    ConversationPart(
                        id=second, conversation_id=conversation.id, part_type="user", seq=2, content="second"
                    ),
                    ExecutionMetric(
                        id=metric_id,
                        conversation_id=conversation.id,
                        call_id=uuid4().hex,
                        execution_type="agent",
                        duration_ms=10,
                    ),
                ]
            )
        original = await get_conversation_recovery_source(db, conversation.id)
        async with db.async_session_factory() as slow, db.async_session_factory() as fast:
            await slow.execute(
                update(ConversationPart).where(ConversationPart.id == first).values(content="slow commit")
            )
            top_xid = await slow.scalar(text("SELECT pg_current_xact_id()::text"))
            async with slow.begin_nested():
                await slow.execute(
                    update(ExecutionMetric).where(ExecutionMetric.id == metric_id).values(duration_ms=20)
                )
                assert await slow.scalar(
                    select(ConversationRecoveryChange.writer_xid).where(
                        ConversationRecoveryChange.entity_id == metric_id
                    )
                ) == int(top_xid)
            await fast.execute(
                update(ConversationPart).where(ConversationPart.id == second).values(content="fast commit")
            )
            await fast.commit()
            interim = await get_conversation_recovery_source(db, conversation.id, original)
            assert interim.parts[first].content == "first"
            assert interim.parts[second].content == "fast commit"
            assert interim.metrics[metric_id].duration_ms == 10
            await slow.commit()
        final = await get_conversation_recovery_source(db, conversation.id, interim)
        assert final.parts[first].content == "slow commit"
        assert final.metrics[metric_id].duration_ms == 20
        assert original.parts[second].content == "second"
        async with db.async_session_factory() as session, session.begin():
            nested = await session.begin_nested()
            await session.execute(
                update(ConversationPart).where(ConversationPart.id == first).values(content="rolled back")
            )
            await nested.rollback()
        unchanged = await get_conversation_recovery_source(db, conversation.id, final)
        assert unchanged.parts[first].content == "slow commit"
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ConversationPart).where(ConversationPart.id == first).values(replaced_at=datetime.now())
            )
            await session.execute(delete(ConversationPart).where(ConversationPart.id == second))
            await session.execute(
                update(ExecutionMetric).where(ExecutionMetric.id == metric_id).values(conversation_id=None)
            )
        removed = await get_conversation_recovery_source(db, conversation.id, unchanged)
        assert removed.parts == {} and removed.metrics == {}
        assert final.parts[first].content == "slow commit"
        async with db.async_session_factory() as session, session.begin():
            assert (
                await session.scalar(
                    select(ConversationRecoveryChange.entity_id).where(ConversationRecoveryChange.entity_id == second)
                )
                == second
            )
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))
        async with db.async_session_factory() as session:
            assert (
                await session.scalars(
                    select(ConversationRecoveryChange).where(
                        ConversationRecoveryChange.conversation_id == conversation.id
                    )
                )
            ).all() == []
            assert await session.get(ExecutionMetric, metric_id) is not None
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))
            await session.execute(delete(ExecutionMetric).where(ExecutionMetric.id == metric_id))


async def test_recovery_index_does_not_invert_parent_part_writer_locks(processing_tenant):
    from sqlalchemy import event, select, update

    db = await get_database()
    conversation = await ConversationService.create_conversation(owner_user_id=canonical_test_user_id("recovery-locks"))
    part_id = uuid4().hex
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ConversationPart(id=part_id, conversation_id=conversation.id, part_type="user", seq=1, content="initial")
        )
    canonical_update_started = asyncio.Event()
    writer = None

    def observe_update(_connection, _cursor, statement, _parameters, _context, _many):
        if asyncio.current_task() is writer and statement.startswith("UPDATE conversation_parts SET"):
            canonical_update_started.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe_update)
    try:
        async with db.async_session_factory() as direct:
            await direct.execute(select(ConversationPart.id).where(ConversationPart.id == part_id).with_for_update())
            writer = asyncio.create_task(
                ConversationPartStore(db).update_conversation_part(part_id, {"content": "canonical writer"})
            )
            async with asyncio.timeout(5):
                await canonical_update_started.wait()
                # The canonical writer now holds the parent while waiting for our part.
                # An index insert with a new parent-FK check would deadlock here.
                await direct.execute(
                    update(ConversationPart).where(ConversationPart.id == part_id).values(content="direct writer")
                )
                await direct.commit()
                result = await writer
            assert result.content == "canonical writer"
        source = await get_conversation_recovery_source(db, conversation.id)
        assert source.parts[part_id].content == "canonical writer"
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe_update)
        if writer is not None and not writer.done():
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_recovery_populated_upgrade_preserves_rows_and_indexes(processing_tenant):
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    import sqlalchemy as sa

    from agentflow_core.database.conversation_recovery import RECOVERY_CHANGE_IDS_SQL
    from agentflow_core.database.migration_models import ConversationRecoveryChange

    schema = "recovery_upgrade_" + uuid4().hex
    with migration_imports():
        script = ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parents[2] / "alembic.ini")))
        migration = script.get_revision("0409_conversation_recovery_changes").module
    db = await get_database()

    def exercise(connection):
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
        connection.execute(sa.text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY)"))
        for table in ("conversation_parts", "execution_metrics"):
            connection.execute(
                sa.text(f"CREATE TABLE {table}(id varchar(255) PRIMARY KEY,conversation_id varchar(255),content text)")
            )
        connection.execute(sa.text("INSERT INTO conversations VALUES ('owned'),('other')"))
        connection.execute(
            sa.text("INSERT INTO conversation_parts SELECT n::text,'owned','unchanged' FROM generate_series(1,10000) n")
        )
        connection.execute(
            sa.text("INSERT INTO execution_metrics VALUES ('metric','owned','retained'),('unbound',NULL,'retained')")
        )
        before = connection.scalar(
            sa.text("SELECT md5(string_agg(row_to_json(p)::text,',' ORDER BY id)) FROM conversation_parts p")
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert connection.scalar(sa.text("SELECT count(*) FROM conversation_recovery_changes")) == 10001
        assert (
            connection.scalar(
                sa.text("SELECT md5(string_agg(row_to_json(p)::text,',' ORDER BY id)) FROM conversation_parts p")
            )
            == before
        )
        inspector = sa.inspect(connection)
        model = ConversationRecoveryChange.__table__
        columns = inspector.get_columns(model.name, schema=schema)
        assert {(c["name"], str(c["type"]), c["nullable"]) for c in columns} == {
            (c.name, str(c.type), c.nullable) for c in model.columns
        }
        assert inspector.get_pk_constraint(model.name, schema=schema)["constrained_columns"] == list(
            model.primary_key.columns.keys()
        )
        assert {c["name"] for c in inspector.get_check_constraints(model.name, schema=schema)} == {
            c.name for c in model.constraints if isinstance(c, sa.CheckConstraint)
        }
        assert inspector.get_indexes(model.name, schema=schema)[0]["column_names"] == [
            "conversation_id",
            "writer_xid",
            "entity_kind",
            "entity_id",
        ]
        connection.execute(sa.text("ANALYZE conversation_recovery_changes"))
        # Model a reader after the seed commit, with one later transaction
        # still active. Visibility/commit ordering is proved against real
        # concurrent transactions in the preceding source-reader regression.
        seed_xid = int(connection.scalar(sa.text("SELECT pg_current_xact_id()::text")))
        snapshot = f"{seed_xid + 1}:{seed_xid + 3}:{seed_xid + 2}"
        plan = connection.scalar(
            sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + RECOVERY_CHANGE_IDS_SQL),
            {"conversation_id": "owned", "snapshot": snapshot},
        )[0]

        def scans(node):
            return [(node.get("Node Type"), node.get("Index Name"), node.get("Actual Rows"))] + [
                item for child in node.get("Plans", []) for item in scans(child)
            ]

        actual = scans(plan["Plan"])
        assert any(index == "ix_recovery_changes_writer" for _, index, _ in actual), actual
        assert not any(kind == "Seq Scan" for kind, _, _ in actual), actual
        print({"recovery_index_rows": 10001, "unchanged_probe_plan": actual, "execution_ms": plan["Execution Time"]})
        connection.execute(sa.text("DELETE FROM conversation_parts WHERE id='1'"))
        assert connection.scalar(sa.text("SELECT count(*) FROM conversation_recovery_changes WHERE entity_id='1'")) == 1
        connection.execute(sa.text("DELETE FROM conversations WHERE id='owned'"))
        assert connection.scalar(sa.text("SELECT count(*) FROM conversation_recovery_changes")) == 0
        connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))

    async with db.async_session_factory() as session, session.begin():
        await session.run_sync(lambda sync: exercise(sync.connection()))


async def test_metric_only_recovery_refreshes_receipt_and_independent_trace_payload(processing_tenant, monkeypatch):
    from sqlalchemy import update

    from agentflow_core.database.migration_models import ExecutionMetric
    from agentflow_core.observability.trace_payloads import TracePhasePayloadWrite

    owner = canonical_test_user_id("receipt-recovery")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    root, metric_id, phase_id = (uuid4().hex for _ in range(3))
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                ConversationPart(
                    id=uuid4().hex, conversation_id=conversation.id, part_type="user", seq=1, content="Question"
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=2,
                    content="Answer",
                    call_id=root,
                    root_call_id=root,
                ),
                ConversationPart(
                    id=phase_id,
                    conversation_id=conversation.id,
                    part_type="phase_request",
                    seq=3,
                    call_id=uuid4().hex,
                    parent_call_id=root,
                    root_call_id=root,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="tool_request",
                    seq=4,
                    call_id=uuid4().hex,
                    parent_call_id=root,
                    root_call_id=root,
                    status="running",
                    tool_name="read",
                ),
                ExecutionMetric(
                    id=metric_id,
                    conversation_id=conversation.id,
                    call_id=root,
                    execution_type="agent",
                    duration_ms=10,
                    custom_metrics={
                        "primary_model": "openai/gpt-4.1",
                        "primary_provider": "openai",
                        "primary_total_tokens": 100,
                        "primary_context_window_size": 128000,
                        "primary_context_usage_percentage": 0.078125,
                    },
                ),
            ]
        )
    snapshot = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
    assert next(m for m in snapshot["messages"] if m["role"] == "assistant")["metadata"]["duration"] == 10
    sources = []
    original = conversation_streams.get_conversation_recovery_source

    async def capture_source(*args, **kwargs):
        source = await original(*args, **kwargs)
        sources.append(source)
        return source

    monkeypatch.setattr(conversation_streams, "get_conversation_recovery_source", capture_source)
    polls = 0

    async def receipt_arrives(*_args, **_kwargs):
        nonlocal polls
        polls += 1
        if polls == 1:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    update(ExecutionMetric).where(ExecutionMetric.id == metric_id).values(duration_ms=20)
                )
            await ConversationPartStore(db).upsert_trace_phase_payloads(
                [TracePhasePayloadWrite(part_id=phase_id, payload={"output_data": {"trace": "current"}})]
            )
        elif polls > 2:
            pytest.fail("The durable receipt never reached the recovery client")

    monkeypatch.setattr(conversation_streams, "wait_for_conversation_stream_change", receipt_arrives)
    stream = conversation_streams._conversation_stream_events(
        conversation.id, owner, tenant_id=processing_tenant, poll_interval=0.01, initial_snapshot=snapshot
    )
    try:
        async with asyncio.timeout(10):
            await anext(stream)
            updated = await anext(stream)
        assistant = next(m for m in updated["content"]["delta"]["messages"] if m["role"] == "assistant")
        assert assistant["metadata"]["duration"] == 20
        assert sources[-1].parts[phase_id].output_data is None
        assert next(part for part in sources[-1].hydrated_parts if part.id == phase_id).output_data == {
            "trace": "current"
        }
        with pytest.raises(ValueError, match="different conversation or tenant database"):
            await original(db, "another-conversation", sources[-1])
    finally:
        await stream.aclose()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


@pytest.mark.parametrize("history", [20, 200])
async def test_live_subscribers_project_only_tail_and_reuse_historical_sidecars(
    processing_tenant, monkeypatch, history, recovery_wake_redis
):
    from sqlalchemy import text, update
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.database.conversation_stream_notifications import (
        capture_conversation_stream_wake_cursor,
        notify_conversation_stream_changed,
    )
    from agentflow_core.observability.trace_payloads import TracePhasePayloadWrite

    owner = canonical_test_user_id("tail-recovery")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    rows, sidecars = [], []
    for index in range(history):
        root, phase = uuid4().hex, uuid4().hex
        rows.extend(
            [
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="user",
                    seq=index * 3 + 1,
                    content="Historical user " + "x" * 2048,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=index * 3 + 2,
                    content="Historical response " + "y" * 2048,
                    call_id=root,
                    root_call_id=root,
                    status="completed",
                ),
                ConversationPart(
                    id=phase,
                    conversation_id=conversation.id,
                    part_type="phase_request",
                    seq=index * 3 + 3,
                    call_id=uuid4().hex,
                    parent_call_id=root,
                    root_call_id=root,
                    tool_name="prepare",
                    status="completed",
                ),
            ]
        )
        rows.append(
            ConversationRun(
                id=uuid4().hex,
                conversation_id=conversation.id,
                root_call_id=root,
                message_id=rows[-3].id,
                status="completed",
                extra_metadata={"historical": index},
            )
        )
        sidecars.append(TracePhasePayloadWrite(part_id=phase, payload={"output_data": {"history": "trace " * 1000}}))
    root, tail = uuid4().hex, uuid4().hex
    rows.extend(
        [
            ConversationPart(
                id=uuid4().hex,
                conversation_id=conversation.id,
                part_type="user",
                seq=history * 3 + 1,
                content="Current question",
            ),
            ConversationPart(
                id=tail,
                conversation_id=conversation.id,
                part_type="agent_text",
                seq=history * 3 + 2,
                content="Beginning",
                extra_metadata={"stream_state": "streaming"},
                call_id=root,
                root_call_id=root,
                status="running",
            ),
            ConversationPart(
                id=uuid4().hex,
                conversation_id=conversation.id,
                part_type="tool_request",
                seq=history * 3 + 3,
                call_id=uuid4().hex,
                parent_call_id=root,
                root_call_id=root,
                tool_name="read",
                status="running",
            ),
        ]
    )
    async with db.async_session_factory() as session, session.begin():
        session.add_all(rows)
    await ConversationPartStore(db).upsert_trace_phase_payloads(sidecars)
    projections, sidecar_reads, signatures, reference_reads = [], [], [], []
    execute = AsyncSession.execute
    reference_scan_rows = []
    payload_parts = []
    payload = stream_projection.part_payload

    def counted_payload(part):
        payload_parts.append(part.id)
        return payload(part)

    monkeypatch.setattr(stream_projection, "part_payload", counted_payload)
    control_reads = []
    stats_reads = []
    read_stats = ConversationStreamStore.get_conversation_parts_stats

    async def counted_stats(*args, **kwargs):
        stats_reads.append(1)
        return await read_stats(*args, **kwargs)

    monkeypatch.setattr(ConversationStreamStore, "get_conversation_parts_stats", counted_stats)
    privacy_read = conversation_streams.load_artifact_privacy_context
    approval_check = TimelineBuilder.has_approval_requests

    async def counted_privacy(*args, **kwargs):
        control_reads.append("privacy")
        return await privacy_read(*args, **kwargs)

    def counted_approvals(parts):
        control_reads.append("approvals")
        return approval_check(parts)

    monkeypatch.setattr(conversation_streams, "load_artifact_privacy_context", counted_privacy)
    monkeypatch.setattr(TimelineBuilder, "has_approval_requests", staticmethod(counted_approvals))
    run_reads = []
    convert_run = conversation_run_store.conversation_run_to_data

    def counted_run(row):
        run_reads.append(row.id)
        return convert_run(row)

    monkeypatch.setattr(conversation_run_store, "conversation_run_to_data", counted_run)

    async def counted_execute(session, statement, *args, **kwargs):
        result = await execute(session, statement, *args, **kwargs)
        if str(statement).startswith("SELECT t.part_id, t.content_hash"):
            if "recovery_trace_ids" in str(statement):
                explain = text("EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) " + str(statement)).bindparams(
                    **statement.compile().params
                )
                plan = (await execute(session, explain, *args, **kwargs)).scalar_one()[0]["Plan"]

                def scan_rows(node):
                    own = (
                        (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
                        if node.get("Alias") == "t"
                        else 0
                    )
                    return own + sum(scan_rows(child) for child in node.get("Plans", []))

                reference_scan_rows.append(scan_rows(plan))
            frozen = result.freeze()
            reference_reads.append(len(frozen.data))
            return frozen()
        return result

    monkeypatch.setattr(AsyncSession, "execute", counted_execute)
    read_sidecars = conversation_part_queries.get_trace_phase_payload_rows
    signature = stream_projection.snapshot_signature

    class CountedTimelineBuilder(TimelineBuilder):
        def __init__(self, parts, *args, **kwargs):
            projections.append(len(parts))
            super().__init__(parts, *args, **kwargs)

    async def counted_sidecars(*args, **kwargs):
        result = await read_sidecars(*args, **kwargs)
        sidecar_reads.append((len(result), sum(len(row["content"]) for row in result)))
        return result

    def counted_signature(value):
        signatures.append(len(value.get("messages", [])))
        return signature(value)

    monkeypatch.setattr(conversation_views, "TimelineBuilder", CountedTimelineBuilder)
    monkeypatch.setattr(conversation_part_queries, "get_trace_phase_payload_rows", counted_sidecars)
    monkeypatch.setattr(stream_projection, "snapshot_signature", counted_signature)
    waiting = asyncio.Event()
    waiting_count = 0
    wait = conversation_streams.wait_for_conversation_stream_change

    async def observed_wait(*args, **kwargs):
        nonlocal waiting_count
        waiting_count += 1
        if waiting_count % 2 == 0:
            waiting.set()
        return await wait(*args, **kwargs)

    monkeypatch.setattr(conversation_streams, "wait_for_conversation_stream_change", observed_wait)
    streams = [
        conversation_streams._conversation_stream_events(
            conversation.id, owner, tenant_id=processing_tenant, poll_interval=20
        )
        for _ in range(2)
    ]
    pending = []
    try:
        initial = [await anext(stream) for stream in streams]
        assert all(event["type"] == "conversation_snapshot" for event in initial)
        assert projections == [history * 3 + 3] * 2
        assert reference_reads == [history, history]
        assert sorted(control_reads) == ["approvals", "approvals", "privacy", "privacy"]
        assert len(payload_parts) == 2 * (history * 3 + 3)
        payload_parts.clear()
        control_reads.clear()
        stats_reads.clear()
        reference_reads.clear()
        run_reads.clear()
        projections.clear()
        sidecar_reads.clear()
        signatures.clear()
        pending = [asyncio.create_task(anext(stream)) for stream in streams]
        async with asyncio.timeout(10):
            await waiting.wait()
            before = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
            assert before.redis_generation is not None
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    update(ConversationPart)
                    .where(ConversationPart.id == tail)
                    .values(content="Current complete answer")
                )
            await notify_conversation_stream_changed(conversation.id, tenant_id=processing_tenant)
            updated = await asyncio.gather(*pending)
            after = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
            assert after.redis_generation == before.redis_generation + 1
        assert projections == [3, 3], projections
        assert len(payload_parts) == 6, len(payload_parts)
        assert control_reads == [], control_reads
        assert stats_reads == [], stats_reads
        assert sum(reference_reads) == 0, reference_reads
        assert reference_scan_rows == [0, 0], reference_scan_rows
        changed_run_rows = len(run_reads)
        assert changed_run_rows == 2 * min(history, conversation_streams.CONVERSATION_STREAM_RUN_LIMIT), run_reads
        assert sum(count for count, _bytes in sidecar_reads) == 0, sidecar_reads
        assert not any(signatures), signatures
        for event in updated:
            assert event["type"] == "conversation_update"
            assert len(event["content"]["delta"]["messages"]) == 1
            assert event["content"]["delta"]["messages"][0]["content"] == "Current complete answer"
            assert not any(key.startswith("_") for key in event["content"]["delta"])
        full = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
        assert updated[0]["content"]["delta"]["messages"][0] == full["messages"][-1]
        print(
            {
                "history_turns": history,
                "subscribers": 2,
                "changed_projection_parts": projections[:2],
                "changed_private_part_payloads": 6,
                "changed_sidecar_rows": 0,
                "changed_historical_control_reads": 0,
                "changed_historical_stats_queries": 0,
                "changed_run_rows_including_bounded_display": changed_run_rows,
                "changed_sidecar_identity_rows": sum(reference_reads[:2]),
                "changed_sidecar_identity_scan_rows": reference_scan_rows[:2],
                "changed_full_history_signatures": 0,
            }
        )
        # Parent-only metadata has no part-change identity, but must not cause a
        # second full-history statistics scan before the exact source refresh.
        waiting.clear()
        stats_reads.clear()
        payload_parts.clear()
        projections.clear()
        pending = [asyncio.create_task(anext(stream)) for stream in streams]
        async with asyncio.timeout(10):
            await waiting.wait()
            assert await ConversationService.update_conversation(conversation.id, title="Renamed recovery fixture")
            await notify_conversation_stream_changed(conversation.id, tenant_id=processing_tenant)
            renamed = await asyncio.gather(*pending)
        assert stats_reads == [], stats_reads
        # Manual renames also change title-state metadata. Preserve the existing
        # full-projection invalidation for conversation metadata changes.
        assert projections == [history * 3 + 3] * 2, projections
        assert len(payload_parts) == 2 * (history * 3 + 3), len(payload_parts)
        for event in renamed:
            assert event["type"] == "conversation_update"
            assert event["content"]["delta"]["conversation"]["title"] == "Renamed recovery fixture"
            assert event["content"]["delta"]["changed_parts"] == []
        print(
            {
                "title_only_history_turns": history,
                "subscribers": 2,
                "historical_stats_queries": 0,
                "private_part_payloads": len(payload_parts),
            }
        )
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for stream in streams:
            await stream.aclose()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_sidecar_only_changes_wake_recovery_without_noop_or_cascade_regressions(
    processing_tenant, monkeypatch, recovery_wake_redis
):
    from datetime import datetime, timezone
    import importlib
    import json

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import select

    from agentflow_core.database.conversation_stream_notifications import capture_conversation_stream_wake_cursor
    from agentflow_core.database.migration_models import AgentLabTracePhasePayload
    from agentflow_core.observability.trace_payloads import TracePhasePayloadWrite

    owner = canonical_test_user_id("sidecar-only-recovery")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    root, user, phase_call, phase_response = [uuid4().hex for _ in range(4)]
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                ConversationPart(id=user, conversation_id=conversation.id, part_type="user", seq=1, content="Question"),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=2,
                    content="Answer",
                    call_id=root,
                    root_call_id=root,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="phase_request",
                    seq=3,
                    call_id=phase_call,
                    parent_call_id=root,
                    root_call_id=root,
                    tool_name="prepare",
                    status="completed",
                ),
                ConversationPart(
                    completed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    id=phase_response,
                    conversation_id=conversation.id,
                    part_type="phase_response",
                    seq=4,
                    call_id=phase_call,
                    parent_call_id=root,
                    root_call_id=root,
                    tool_name="prepare",
                    status="completed",
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="tool_request",
                    seq=5,
                    call_id=uuid4().hex,
                    parent_call_id=root,
                    root_call_id=root,
                    tool_name="read",
                    status="running",
                ),
            ]
        )
    payload = {"output_data": {"trace": "original trace value"}}
    await ConversationPartStore(db).upsert_trace_phase_payloads(
        [TracePhasePayloadWrite(part_id=phase_response, payload=payload)]
    )
    migration = importlib.import_module("agentflow_core.migrations.versions.0417_recovery_trace_changes")

    def migrate(connection, operation):
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        getattr(migration, operation)()

    # Exercise an additive populated upgrade; existing source bytes/links must survive untouched.
    async with db.engine.begin() as connection:
        await connection.run_sync(lambda sync: migrate(sync, "downgrade"))
        await connection.run_sync(lambda sync: migrate(sync, "upgrade"))
    initial = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
    assert "original trace value" in json.dumps(initial["messages"])
    source = initial["_recovery_source"]
    before = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
    await ConversationPartStore(db).upsert_trace_phase_payloads(
        [TracePhasePayloadWrite(part_id=phase_response, payload=payload)]
    )
    assert (
        await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
    ).redis_generation == before.redis_generation
    assert (
        await ConversationStreamStore(db).get_conversation_stream_change_token(
            conversation.id, recovery_snapshot=source.snapshot
        )
    )["recovery_changed"] is False
    waiting = asyncio.Event()
    wait = conversation_streams.wait_for_conversation_stream_change

    async def observe_wait(*args, **kwargs):
        waiting.set()
        return await wait(*args, **kwargs)

    monkeypatch.setattr(conversation_streams, "wait_for_conversation_stream_change", observe_wait)
    stream = conversation_streams._conversation_stream_events(
        conversation.id, owner, tenant_id=processing_tenant, poll_interval=20, initial_snapshot=initial
    )
    pending = None
    try:
        await anext(stream)
        pending = asyncio.create_task(anext(stream))
        async with asyncio.timeout(10):
            await waiting.wait()
            await ConversationPartStore(db).upsert_trace_phase_payloads(
                [TracePhasePayloadWrite(part_id=phase_response, payload={"output_data": {"trace": "new trace value"}})]
            )
            update = await pending
        assert update["type"] == "conversation_update"
        assert "new trace value" in json.dumps(update["content"]["delta"]["messages"])
        assert "original trace value" not in json.dumps(update["content"]["delta"]["messages"])
        after = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
        assert after.redis_generation == before.redis_generation + 1
        updated = await get_conversation_recovery_source(db, conversation.id, source)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                delete(AgentLabTracePhasePayload).where(AgentLabTracePhasePayload.part_id == phase_response)
            )
        assert (
            await ConversationStreamStore(db).get_conversation_stream_change_token(
                conversation.id, recovery_snapshot=updated.snapshot
            )
        )["recovery_changed"] is True
        removed = await get_conversation_recovery_source(db, conversation.id, updated)
        assert next(part for part in removed.hydrated_parts if part.id == phase_response).output_data is None
        await ConversationPartStore(db).upsert_trace_phase_payloads(
            [TracePhasePayloadWrite(part_id=phase_response, payload=payload)]
        )
        restored = await get_conversation_recovery_source(db, conversation.id, removed)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(ConversationPart).where(ConversationPart.id == phase_response))
            assert (
                await session.scalar(
                    select(AgentLabTracePhasePayload.part_id).where(AgentLabTracePhasePayload.part_id == phase_response)
                )
                is None
            )
        cascaded = await get_conversation_recovery_source(db, conversation.id, restored)
        assert phase_response not in cascaded.parts and phase_response not in cascaded.trace_references
        primary_before = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
        assert await ConversationPartStore(db).update_conversation_part(user, {"content": "Edited question"})
        primary_after = await capture_conversation_stream_wake_cursor(conversation.id, tenant_id=processing_tenant)
        assert primary_after.redis_generation == primary_before.redis_generation + 1
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_tail_projection_refreshes_independent_historical_artifact_visibility(processing_tenant, monkeypatch):
    import json

    from sqlalchemy import update

    from agentflow_core.database.migration_models import ArtifactInstance

    owner = canonical_test_user_id("recovery-artifact-visibility")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    db = await get_database()
    artifact, old_root, root, tail = [uuid4().hex for _ in range(4)]
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                ConversationPart(
                    id=uuid4().hex, conversation_id=conversation.id, part_type="user", seq=1, content="Old question"
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=2,
                    content=json.dumps(
                        {
                            "artifact_id": artifact,
                            "artifact_type": "html_canvas",
                            "content": {"html": "visibility-secret"},
                        }
                    ),
                    call_id=old_root,
                    root_call_id=old_root,
                ),
                ConversationPart(
                    id=uuid4().hex, conversation_id=conversation.id, part_type="user", seq=3, content="Current question"
                ),
                ConversationPart(
                    id=tail,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=4,
                    content="Beginning",
                    call_id=root,
                    root_call_id=root,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation.id,
                    part_type="tool_request",
                    seq=5,
                    tool_name="read",
                    status="running",
                    call_id=uuid4().hex,
                    parent_call_id=root,
                    root_call_id=root,
                ),
                ArtifactInstance(
                    id=artifact,
                    conversation_id=conversation.id,
                    artifact_type="html_canvas",
                    content={"html": "visibility-secret"},
                ),
            ]
        )
    original = conversation_views.TimelineBuilder.build
    projected = []

    def measure(self, *args, **kwargs):
        projected.append(len(self._parts))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(conversation_views.TimelineBuilder, "build", measure)
    try:
        initial = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
        assert "visibility-secret" in json.dumps(initial["messages"])
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ConversationPart).where(ConversationPart.id == tail).values(content="Continuing")
            )
        current = await conversation_streams._build_conversation_stream_snapshot(
            conversation.id, owner, recovery_source=initial["_recovery_source"], previous_snapshot=initial
        )
        assert projected == [5, 3]
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ConversationPart)
                .where(ConversationPart.conversation_id == conversation.id, ConversationPart.seq == 1)
                .values(content="Corrected old question")
            )
        current = await conversation_streams._build_conversation_stream_snapshot(
            conversation.id, owner, recovery_source=current["_recovery_source"], previous_snapshot=current
        )
        assert projected == [5, 3, 5]
        assert "Corrected old question" in json.dumps(current["messages"])
        # A sidecar privacy change without any historical part-body update must invalidate the prefix.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ArtifactInstance).where(ArtifactInstance.id == artifact).values(draft_owner_call_id=uuid4().hex)
            )
        refreshed = await conversation_streams._build_conversation_stream_snapshot(
            conversation.id, owner, recovery_source=current["_recovery_source"], previous_snapshot=current
        )
        assert projected == [5, 3, 5, 5]
        assert "visibility-secret" not in json.dumps(refreshed["messages"])
        authoritative = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
        assert refreshed["messages"] == authoritative["messages"]
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_run_recovery_populated_upgrade_late_commit_rollback_and_delete(processing_tenant):
    """Run-only lifecycle writes must update historical snapshots without rereading run history."""
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import select, text, update

    from agentflow_core.database.migration_models import ConversationRecoveryChange

    db = await get_database()
    owner = canonical_test_user_id("run-recovery")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    first, second, part_id, root = (uuid4().hex for _ in range(4))
    migration = importlib.import_module("agentflow_core.migrations.versions.0421_conversation_run_recovery_changes")
    artifact_migration = importlib.import_module("agentflow_core.migrations.versions.0423_artifact_control_recovery")

    async def migrate(operation, *, artifacts=False):
        def run(connection):
            context = MigrationContext.configure(connection)
            with context.begin_transaction(), Operations.context(context):
                getattr(artifact_migration if artifacts else migration, operation)()

        async with db.engine.begin() as connection:
            await connection.run_sync(run)

    async def source_rows(session):
        return (
            await session.execute(
                text(
                    "SELECT id,xmin::text,md5(extra_metadata::text) FROM conversation_runs "
                    "WHERE conversation_id=:id ORDER BY id"
                ),
                {"id": conversation.id},
            )
        ).all()

    try:
        await migrate("downgrade", artifacts=True)
        await migrate("downgrade")
        async with db.async_session_factory() as session, session.begin():
            session.add(
                ConversationPart(
                    id=part_id,
                    conversation_id=conversation.id,
                    part_type="agent_text",
                    seq=1,
                    content="Historical answer",
                    call_id=root,
                    root_call_id=root,
                    status="completed",
                )
            )
            session.add_all(
                [
                    ConversationRun(
                        id=first,
                        conversation_id=conversation.id,
                        root_call_id=root,
                        status="completed",
                        extra_metadata={"agent_id": "original-agent"},
                    ),
                    ConversationRun(
                        id=second,
                        conversation_id=conversation.id,
                        status="completed",
                        extra_metadata={"label": "original"},
                    ),
                ]
            )
        async with db.async_session_factory() as session:
            original_rows = await source_rows(session)
        await migrate("upgrade")
        await migrate("upgrade", artifacts=True)
        async with db.async_session_factory() as session:
            assert await source_rows(session) == original_rows
            assert set(
                (
                    await session.scalars(
                        select(ConversationRecoveryChange.entity_id).where(
                            ConversationRecoveryChange.conversation_id == conversation.id,
                            ConversationRecoveryChange.entity_kind == "run",
                        )
                    )
                ).all()
            ) == {first, second}
        original_snapshot = await conversation_streams._build_conversation_stream_snapshot(conversation.id, owner)
        initial = original_snapshot["_recovery_source"]
        assert initial.runs[first].metadata["agent_id"] == "original-agent"
        async with db.async_session_factory() as slow, db.async_session_factory() as fast:
            await slow.execute(
                update(ConversationRun)
                .where(ConversationRun.id == first)
                .values(extra_metadata={"agent_id": "corrected-agent"})
            )
            await fast.execute(
                update(ConversationRun).where(ConversationRun.id == second).values(error_info={"code": "late-receipt"})
            )
            await fast.commit()
            interim = await get_conversation_recovery_source(db, conversation.id, initial)
            assert interim.runs[first].metadata["agent_id"] == "original-agent"
            assert interim.runs[second].error_info == {"code": "late-receipt"}
            await slow.commit()
        final = await get_conversation_recovery_source(db, conversation.id, interim)
        assert final.runs[first].metadata["agent_id"] == "corrected-agent"
        assert initial.runs[first].metadata["agent_id"] == "original-agent"
        changed = await conversation_streams._build_conversation_stream_snapshot(
            conversation.id, owner, recovery_source=initial, previous_snapshot=original_snapshot
        )
        assert (
            next(m for m in changed["messages"] if m["role"] == "assistant")["metadata"]["agent_id"]
            == "corrected-agent"
        )
        async with db.async_session_factory() as session, session.begin():
            nested = await session.begin_nested()
            await session.execute(
                update(ConversationRun)
                .where(ConversationRun.id == first)
                .values(extra_metadata={"agent_id": "rolled-back-agent"})
            )
            await nested.rollback()
        unchanged = await get_conversation_recovery_source(db, conversation.id, final)
        assert unchanged.runs[first].metadata["agent_id"] == "corrected-agent"
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(ConversationRun).where(ConversationRun.id == second))
        removed = await get_conversation_recovery_source(db, conversation.id, unchanged)
        assert set(removed.runs) == {first}
        assert second in final.runs
        # Rolling readers may ignore the extra identity kind. Downgrade removes only
        # derived run identities, never source lifecycle rows.
        await migrate("downgrade", artifacts=True)
        await migrate("downgrade")
        async with db.async_session_factory() as session:
            assert await session.get(ConversationRun, first) is not None
        await migrate("upgrade")
        await migrate("upgrade", artifacts=True)
        assert set((await get_conversation_recovery_source(db, conversation.id)).runs) == {first}
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_artifact_controls_populated_upgrade_late_decision_rollback_and_delete(processing_tenant, monkeypatch):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text, update

    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.database.migration_models import ArtifactInstance
    from agentflow_core.models.approval_models import ApprovalRequest, ApprovalStatus

    db = await get_database()
    owner = canonical_test_user_id("artifact-control-recovery")
    conversation = await ConversationService.create_conversation(owner_user_id=owner)
    request = ApprovalRequest(
        tool_id="local-fixture-tool",
        tool_name="local_fixture",
        arguments={},
        conversation_id=conversation.id,
        user_id=owner,
        call_id=uuid4().hex,
    )
    tail, interaction, root = (uuid4().hex for _ in range(3))
    migration = importlib.import_module("agentflow_core.migrations.versions.0423_artifact_control_recovery")

    async def migrate(operation):
        def run(connection):
            with Operations.context(MigrationContext.configure(connection)):
                getattr(migration, operation)()

        async with db.engine.begin() as connection:
            await connection.run_sync(run)

    async def snapshot(previous=None):
        return await conversation_streams._build_conversation_stream_snapshot(
            conversation.id,
            owner,
            recovery_source=previous["_recovery_source"] if previous is not None else None,
            previous_snapshot=previous,
        )

    async def artifact_bytes(session):
        return (
            await session.execute(
                text("SELECT xmin::text,md5(content::text),md5(state::text) FROM artifact_instances WHERE id=:id"),
                {"id": request.id},
            )
        ).one()

    reads = []
    privacy = conversation_streams.load_artifact_privacy_context
    approvals = TimelineBuilder.has_approval_requests

    async def observed_privacy(*args, **kwargs):
        reads.append("privacy")
        return await privacy(*args, **kwargs)

    def observed_approvals(parts):
        reads.append("approvals")
        return approvals(parts)

    monkeypatch.setattr(conversation_streams, "load_artifact_privacy_context", observed_privacy)
    monkeypatch.setattr(TimelineBuilder, "has_approval_requests", staticmethod(observed_approvals))
    try:
        await migrate("downgrade")
        assert await ArtifactService.create_approval_artifact(request) is not None
        async with db.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    ConversationPart(
                        id=tail,
                        conversation_id=conversation.id,
                        part_type="agent_text",
                        seq=1,
                        content="Waiting",
                        call_id=root,
                        root_call_id=root,
                    ),
                    ConversationPart(
                        id=interaction,
                        conversation_id=conversation.id,
                        part_type="agent_text",
                        seq=2,
                        call_id=request.call_id,
                        parent_call_id=root,
                        root_call_id=root,
                        tool_name="local_fixture",
                        extra_metadata={
                            "interaction_event_type": "approval_required",
                            "interaction_payload": {"id": request.id, "tool_name": request.tool_name},
                        },
                    ),
                ]
            )
        async with db.async_session_factory() as session:
            original_bytes = await artifact_bytes(session)
        await migrate("upgrade")
        async with db.async_session_factory() as session:
            assert await artifact_bytes(session) == original_bytes
        initial = await snapshot()
        assert initial["_projection_controls"]["approvals"][0].status == ApprovalStatus.PENDING
        reads.clear()
        async with db.async_session_factory() as slow, db.async_session_factory() as fast:
            await slow.execute(
                update(ArtifactInstance)
                .where(ArtifactInstance.id == request.id)
                .values(
                    state=ArtifactInstance.state.op("||")(
                        {"status": "approved", "responded_at": request.timestamp.isoformat()}
                    )
                )
            )
            await fast.execute(
                update(ConversationPart).where(ConversationPart.id == tail).values(content="Still waiting")
            )
            await fast.commit()
            interim = await snapshot(initial)
            assert reads == []
            assert interim["_projection_controls"]["approvals"][0].status == ApprovalStatus.PENDING
            await slow.commit()
        decided = await snapshot(interim)
        approval = decided["_projection_controls"]["approvals"][0]
        assert approval.status == ApprovalStatus.APPROVED and approval.ended_at == request.timestamp
        events = [
            event
            for message in decided["messages"]
            for event in message.get("unifiedEvents", [])
            if event["type"] == "approval_required"
        ]
        assert len(events) == 1
        assert events[0]["metadata"]["approval_status"] == "approved"
        assert events[0]["metadata"]["approval_wait_ms"] == 0
        assert sorted(reads) == ["approvals", "privacy"]
        reads.clear()
        async with db.async_session_factory() as session, session.begin():
            nested = await session.begin_nested()
            await session.execute(
                update(ArtifactInstance)
                .where(ArtifactInstance.id == request.id)
                .values(state=ArtifactInstance.state.op("||")({"status": "rejected"}))
            )
            await nested.rollback()
        unchanged = await snapshot(decided)
        assert reads == []
        assert unchanged["_projection_controls"]["approvals"][0].status == ApprovalStatus.APPROVED
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(ArtifactInstance).where(ArtifactInstance.id == request.id))
        removed = await snapshot(unchanged)
        assert sorted(reads) == ["approvals", "privacy"]
        assert removed["_projection_controls"]["approvals"] == []
        reads.clear()
        # A raw part can add/remove an approval predicate independently of artifact state.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ConversationPart).where(ConversationPart.id == interaction).values(extra_metadata={})
            )
        changed_part = await snapshot(removed)
        assert sorted(reads) == ["approvals", "privacy"]
        authoritative = await snapshot()
        assert changed_part["messages"] == authoritative["messages"]
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation.id))


async def test_run_clock_and_recent_display_use_scoped_ordered_index(processing_tenant):
    from datetime import datetime, timezone
    import json

    from sqlalchemy import event, text
    from sqlalchemy.dialects import postgresql

    db = await get_database()
    owner = canonical_test_user_id("recovery-run-index")
    target = await ConversationService.create_conversation(owner_user_id=owner)
    other = await ConversationService.create_conversation(owner_user_id=owner)
    try:
        async with db.async_session_factory() as session:
            for conversation, count, timestamp in (
                (target, 20000, datetime(2000, 1, 1, tzinfo=timezone.utc)),
                (other, 50000, datetime(2020, 1, 1, tzinfo=timezone.utc)),
            ):
                await session.execute(
                    text(
                        "INSERT INTO conversation_runs(id,conversation_id,status,started_at,updated_at) "
                        "SELECT :prefix||n,:conversation,'completed',"
                        "CAST(:time AS timestamptz),CAST(:time AS timestamptz) "
                        "FROM generate_series(1,:count) n"
                    ),
                    {"prefix": uuid4().hex, "conversation": conversation.id, "time": timestamp, "count": count},
                )
            await session.execute(text("ANALYZE conversation_runs"))
            await session.commit()
            clock_statements = []

            def capture_clock(_connection, statement, _multiparams, _params, _options):
                clock_statements.append(str(statement))

            event.listen(db.engine.sync_engine, "before_execute", capture_clock)
            try:
                token = await ConversationStreamStore(db).get_conversation_stream_change_token(target.id)
            finally:
                event.remove(db.engine.sync_engine, "before_execute", capture_clock)
            assert token["runs_updated_at"] == datetime(2000, 1, 1, tzinfo=timezone.utc)
            assert len(clock_statements) == 1
            clock = (
                await session.scalar(
                    text("EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) " + clock_statements[0]),
                    {"conversation_id": target.id},
                )
            )[0]
            # Compile the production list statement, including its full row projection.
            statement = conversation_run_store.conversation_runs_query(
                target.id, limit=conversation_streams.CONVERSATION_STREAM_RUN_LIMIT
            )
            recent = (
                await session.scalar(
                    text(
                        "EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) "
                        + str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
                    )
                )
            )[0]
        print(json.dumps({"target_runs": 20000, "other_runs": 50000, "clock_plan": clock, "recent_plan": recent}))
        index = "idx_conversation_runs_recovery_updated"
        assert index in json.dumps(clock), clock
        assert index in json.dumps(recent), recent

        def examined(node):
            own = (
                (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
                if node.get("Relation Name") == "conversation_runs"
                else 0
            )
            return own + sum(examined(child) for child in node.get("Plans", []))

        assert examined(clock["Plan"]) == 1
        assert examined(recent["Plan"]) == conversation_streams.CONVERSATION_STREAM_RUN_LIMIT
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id.in_([target.id, other.id])))
