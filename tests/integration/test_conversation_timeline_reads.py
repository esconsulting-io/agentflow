"""Protect timeline contents and pool capacity as lane histories grow."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints import conversation_streams
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database import conversation_part_queries
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.conversation_timeline_store import (
    ConversationTimelineStore,
    TimelineAttachment,
    TimelineMetric,
)
from agentflow_core.database.execution_metric_store import ExecutionMetricStore
from agentflow_core.database.migration_models import (
    Attachment,
    Conversation,
    ConversationGrant,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ExecutionMetric,
)
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.observability.trace_payloads import encode_trace_phase_payload

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("interaction", ["approval_required", "question_required"])
@pytest.mark.parametrize(
    ("terminal_status", "has_live_terminal"),
    [
        ("completed", True),
        ("failed", True),
        ("cancelled", True),
        ("completed", False),
    ],
)
async def test_nested_execution_keeps_durable_order_across_incremental_reads_and_reload(
    processing_tenant, interaction, terminal_status, has_live_terminal
):
    """A delegated artifact/interaction must not jump ahead of earlier root output on reload."""
    db = await get_database()
    conversation_id = uuid4().hex
    now = datetime(2026, 1, 1)
    rows = [
        {"part_type": "user", "seq": 0, "content": "Create a report"},
        {"part_type": "agent_text", "seq": 10, "call_id": "root", "content": "Delegating."},
        {
            "part_type": "sub_agent_request",
            "seq": 20,
            "call_id": "child",
            "parent_call_id": "root",
            "tool_name": "Research",
        },
        {"part_type": "agent_text", "seq": 30, "call_id": "root", "content": "Creating the report."},
        {
            "part_type": "agent_reasoning",
            "seq": 40,
            "call_id": "child",
            "parent_call_id": "child",
            "content": "Checking sources.",
        },
        {
            "part_type": "tool_request",
            "seq": 50,
            "call_id": "create",
            "parent_call_id": "child",
            "tool_name": "create_artifact",
        },
        {
            "part_type": "agent_text",
            "seq": 60,
            "call_id": "create",
            "parent_call_id": "create",
            "content": "",
            "extra_metadata": {"interaction_event_type": interaction, "interaction_payload": {"id": "request"}},
        },
        {"part_type": "agent_text", "seq": 70, "call_id": "root", "content": "Waiting for the report."},
        {
            "part_type": "tool_response",
            "seq": 80,
            "call_id": "create",
            "parent_call_id": "child",
            "tool_name": "create_artifact",
            "status": terminal_status,
            "completed_at": now,
            "error_info": {"error_type": "ToolError", "error_message": "Fixture failure"}
            if terminal_status == "failed"
            else None,
            "output_data": {"artifact_id": "art_report"},
            "extra_metadata": {"terminal_event_seq": 80} if has_live_terminal else {},
        },
        {
            "part_type": "agent_text",
            "seq": 90,
            "call_id": "child",
            "parent_call_id": "child",
            "content": "Report created.",
        },
        {
            "part_type": "sub_agent_response",
            "seq": 100,
            "extra_metadata": {"terminal_event_seq": 100} if has_live_terminal else {},
            "call_id": "child",
            "parent_call_id": "root",
            "tool_name": "Research",
            "status": "completed",
            "completed_at": now,
        },
        {"part_type": "agent_text", "seq": 110, "call_id": "root", "content": "Report ready."},
    ]
    expected = [
        ("delta", "root", 10),
        ("start", "child", 20),
        ("delta", "root", 30),
        ("delta", "child", 40),
        ("start", "create", 50),
        (interaction, "create", 60),
        ("delta", "root", 70),
        ("error" if terminal_status == "failed" else "end", "create", 80),
        ("delta", "child", 90),
        ("end", "child", 100),
        ("delta", "root", 110),
    ]
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat"))
        await session.commit()
    try:
        # Read through the real DB/projection boundary while the child is active,
        # after it completes, and again from a fresh read of the completed turn.
        for start, stop, visible_count in [(0, 8, 7), (8, 12, 11), (12, 12, 11)]:
            async with db.async_session_factory() as session:
                for row in rows[start:stop]:
                    session.add(
                        ConversationPart(
                            id=uuid4().hex,
                            conversation_id=conversation_id,
                            root_call_id="root",
                            started_at=now,
                            **row,
                        )
                    )
                await session.commit()
            loaded = await ConversationTimelineStore(db).get_conversation_timeline_data(
                conversation_id,
                user_id="fixture",
                run_limit=3,
                require_user_grant=False,
            )
            assert loaded is not None
            messages = TimelineBuilder(loaded.parts, metrics=[]).build()
            events = next(message for message in messages if message["role"] == "assistant")["unifiedEvents"]
            actual = [
                (event["type"], event["call_id"], event["seq"])
                for event in events
                if not (event["call_id"] == "root" and event["type"] in {"start", "end"})
            ]
            assert actual == expected[:visible_count]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


@pytest.mark.parametrize(
    ("grant", "partition", "require_grant", "missing", "allowed"),
    [
        ("viewer", "partition-a", True, False, True),
        ("owner", "partition-a", True, False, True),
        ("editor", "partition-a", True, False, True),
        ("revoked", "partition-a", True, False, False),
        ("other-user", "partition-a", True, False, False),
        ("tenant", "partition-a", True, False, True),
        ("none", "partition-a", True, False, False),
        ("viewer", "partition-b", True, False, False),
        ("viewer", None, True, False, True),
        ("none", "partition-a", False, False, True),
        ("none", "partition-b", False, False, False),
        ("viewer", "partition-a", True, True, False),
    ],
)
async def test_timeline_only_reads_contents_after_matching_grant_and_runtime_partition(
    processing_tenant,
    grant,
    partition,
    require_grant,
    missing,
    allowed,
):
    db = await get_database()
    conversation_id, user_id = uuid4().hex, uuid4().hex
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id, origin_type="user_chat", owner_user_id=user_id, scope_partition_key="partition-a"
            )
        )
        await session.flush()
        if grant != "none":
            session.add(
                ConversationGrant(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    grantee_type="tenant" if grant == "tenant" else "user",
                    grantee_id="*" if grant == "tenant" else "other-user" if grant == "other-user" else user_id,
                    access_level=grant if grant in ("owner", "editor") else "viewer",
                    grant_source="owner" if grant == "owner" else None,
                    revoked_at=datetime(2026, 1, 1) if grant == "revoked" else None,
                )
            )
        await session.commit()
    engine = db.engine.sync_engine
    counts = {"sql": 0, "checkouts": 0}

    def query(*args):
        counts["sql"] += 1

    def checkout(*args):
        counts["checkouts"] += 1

    event.listen(engine, "after_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        actual = await ConversationTimelineStore(db).get_conversation_timeline_data(
            uuid4().hex if missing else conversation_id,
            user_id=user_id,
            run_limit=3,
            require_user_grant=require_grant,
            scope_partition_key=partition,
        )
        assert (actual is not None) is allowed
        if actual is not None:
            assert actual.conversation.id == conversation_id
            expected_level = grant if grant in ("owner", "editor") else "viewer"
            assert actual.conversation.access_level == (expected_level if require_grant else None)
            assert actual.parts == []
            assert actual.conversation.has_active_generation is False
        assert counts == {"sql": 6 if allowed else 1, "checkouts": 1}
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "after_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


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
        session.add_all(
            [
                Conversation(id=conversation_id, origin_type="user_chat"),
                Conversation(id=other_id, origin_type="user_chat"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ConversationGrant(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id=user_id,
                    access_level="viewer",
                ),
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
                        status="running" if i == 0 else "failed" if i % 2 else "completed",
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
        expected_conversation = await ConversationStore(db).get_conversation(conversation_id, user_id=user_id)
        expected = (
            await ExecutionMetricStore(db).get_conversation_metrics(conversation_id),
            await AttachmentStore(db).get_conversation_attachments(conversation_id),
            await ConversationPartReadStore(db).get_conversation_parts(conversation_id),
            await ConversationMarkerStore(db).list_conversation_markers(
                conversation_id, user_id=user_id, state="active", limit=None
            ),
            await conversation_run_store(db).list_conversation_runs(conversation_id, limit=3),
        )
        engine = db.engine.sync_engine
        counts = {"sql": 0, "checkouts": 0}

        def query(*args):
            counts["sql"] += 1

        def checkout(*args):
            counts["checkouts"] += 1

        original = conversation_part_queries.decode_trace_phase_payload_rows

        def decode(parts, rows):
            assert engine.pool.checkedout() == 0, "Decoding must not occupy a pool slot"
            return original(parts, rows)

        monkeypatch.setattr(conversation_part_queries, "decode_trace_phase_payload_rows", decode)
        event.listen(engine, "after_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        try:
            actual = await ConversationTimelineStore(db).get_conversation_timeline_data(
                conversation_id, user_id=user_id, run_limit=3
            )
        finally:
            event.remove(engine, "after_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
        assert actual is not None
        assert actual.conversation == expected_conversation
        assert actual.conversation.has_active_generation is True
        assert actual.metrics == [TimelineMetric.model_validate(row.model_dump()) for row in expected[0]]
        assert actual.attachments == [TimelineAttachment.model_validate(row.model_dump()) for row in expected[1]]
        assert (actual.parts, actual.markers, actual.runs) == expected[2:]
        assert len(actual.parts) == count + 1
        assert actual.parts[-1].input_data == payload["input_data"]
        assert len(actual.markers) == 201
        assert len(actual.runs) == min(count, 3)
        assert counts == {"sql": 7, "checkouts": 1}
        assert engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_([conversation_id, other_id])))
            await session.commit()


async def test_timeline_projection_preserves_rendered_metrics_and_uploads(processing_tenant):
    db = await get_database()
    conversation_id, user_part_id, call_id, attachment_id = [uuid4().hex for _ in range(4)]
    now = datetime(2026, 1, 1)
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat"))
        await session.flush()
        session.add_all(
            [
                ConversationGrant(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id="fixture",
                    access_level="viewer",
                ),
                ConversationPart(
                    id=user_part_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=0,
                    content="Read this upload",
                    started_at=now,
                ),
                ConversationPart(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=1,
                    content="Here is the answer",
                    call_id=call_id,
                    root_call_id=call_id,
                    started_at=datetime(1960, 1, 1),
                ),
                ExecutionMetric(
                    id=uuid4().hex,
                    call_id=call_id,
                    conversation_id=conversation_id,
                    execution_type="agent",
                    timestamp=now,
                    duration_ms=123,
                    models_used=["unrelated-model"] * 100,
                    error_message="unused diagnostic" * 1000,
                    custom_metrics={
                        "primary_model": "openai/gpt-4.1",
                        "primary_provider": "openai",
                        "primary_total_tokens": 100,
                        "primary_input_tokens": 80,
                        "primary_output_tokens": 20,
                        "primary_context_window_size": 128000,
                        "primary_context_usage_percentage": 0.078125,
                    },
                ),
            ]
        )
        await session.flush()
        session.add(
            Attachment(
                id=attachment_id,
                conversation_id=conversation_id,
                part_id=user_part_id,
                filename="Fixture.pdf",
                file_type="pdf",
                file_size=10,
                uploaded_at=now,
                extra_metadata={"estimated_tokens": 25, "summary": "Upload summary"},
            )
        )
        await session.commit()
    try:
        expected = TimelineBuilder(
            await ConversationPartReadStore(db).get_conversation_parts(conversation_id),
            await ExecutionMetricStore(db).get_conversation_metrics(conversation_id),
            await AttachmentStore(db).get_conversation_attachments(conversation_id),
        ).build()
        bundle = await ConversationTimelineStore(db).get_conversation_timeline_data(
            conversation_id, user_id="fixture", run_limit=3
        )
        assert bundle is not None
        actual = TimelineBuilder(bundle.parts, bundle.metrics, bundle.attachments).build()
        assert actual == expected
        assert actual[0]["attachments"] == [
            {
                "file_id": attachment_id,
                "original_name": "Fixture.pdf",
                "file_type": "pdf",
                "file_size": 10,
                "estimated_tokens": 25,
                "summary": "Upload summary",
            }
        ]
        assert actual[1]["timestamp"] == 1767225600000
        assert actual[1]["metadata"]["duration"] == 123
        assert actual[1]["metadata"]["tokens"] == 100
        assert actual[1]["metadata"]["model"] == "openai/gpt-4.1"
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


@pytest.mark.parametrize(
    "failure,stage",
    [(SQLAlchemyError, stage) for stage in range(1, 7)] + [(asyncio.CancelledError, stage) for stage in range(1, 8)],
)
async def test_timeline_returns_lease_on_query_failure_or_cancellation(processing_tenant, failure, stage):
    db = await get_database()
    engine = db.engine.sync_engine
    conversation_id, part_id = uuid4().hex, uuid4().hex
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat"))
        await session.flush()
        session.add_all(
            [
                ConversationGrant(
                    id=uuid4().hex,
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id="fixture",
                    access_level="viewer",
                ),
                ConversationPart(
                    id=part_id,
                    conversation_id=conversation_id,
                    part_type="phase_response",
                    seq=0,
                    input_data={"stub": True},
                ),
            ]
        )
        await session.commit()
    calls = 0

    def fail(*args):
        nonlocal calls
        calls += 1
        if calls == stage:
            raise failure("Interrupted timeline read")

    try:
        event.listen(engine, "after_cursor_execute", fail)
        try:
            with pytest.raises(failure, match="Interrupted timeline read"):
                await ConversationTimelineStore(db).get_conversation_timeline_data(
                    conversation_id, user_id="fixture", run_limit=None
                )
        finally:
            event.remove(engine, "after_cursor_execute", fail)
        assert calls == stage
        assert engine.pool.checkedout() == 0
        recovered = await ConversationTimelineStore(db).get_conversation_timeline_data(
            conversation_id, user_id="fixture", run_limit=None
        )
        assert recovered is not None
        assert recovered.conversation.id == conversation_id
        assert [(part.id, part.input_data) for part in recovered.parts] == [(part_id, {"stub": True})]
        assert engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


async def test_timeline_propagates_diagnostic_payload_database_failure_and_releases_lease(processing_tenant):
    db = await get_database()
    conversation_id, part_id = uuid4().hex, uuid4().hex
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat"))
        await session.flush()
        session.add(
            ConversationGrant(
                id=uuid4().hex,
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id="fixture",
                access_level="viewer",
            )
        )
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
        with pytest.raises(SQLAlchemyError):
            await ConversationTimelineStore(db).get_conversation_timeline_data(
                conversation_id, user_id="fixture", run_limit=3
            )
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("ALTER TABLE timeline_test_payloads RENAME TO agent_lab_trace_phase_payloads"))
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


@pytest.mark.parametrize(
    ("origin_type", "origin_metadata", "input_role"),
    [
        ("user_chat", {"surface": "internal_eval"}, "event"),
        ("experiment", {"surface": "internal_eval"}, "user"),
        ("experiment", {"surface": "other"}, "event"),
    ],
)
async def test_timeline_http_retains_old_run_identity_and_observes_committed_revocation(
    processing_tenant, origin_type, origin_metadata, input_role
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.endpoints import conversations
    from agentflow_core.execution.runtime_partition import bound_scope_partition
    from tests.fixtures.principals import authenticated_principal_fixture

    db = await get_database()
    conversation_id, reply_id, grant_id, input_id = [uuid4().hex for _ in range(4)]
    principal = authenticated_principal_fixture(user_id=f"timeline-{uuid4()}", tenant_name=processing_tenant)
    now = datetime(2026, 1, 1)
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type=origin_type,
                origin_metadata=origin_metadata,
                scope_partition_key="partition-a",
            )
        )
        await session.flush()
        session.add_all(
            [
                ConversationGrant(
                    id=grant_id,
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id=principal.user_id,
                    access_level="viewer",
                ),
                ConversationPart(
                    id=input_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=0,
                    content="Hello",
                    started_at=now,
                ),
                ConversationPart(
                    id=reply_id,
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=1,
                    call_id=reply_id,
                    root_call_id=reply_id,
                    content="Historical reply",
                    started_at=now,
                ),
                *[
                    ConversationRun(
                        id=uuid4().hex,
                        conversation_id=conversation_id,
                        root_call_id=reply_id if i == 0 else uuid4().hex,
                        message_id=input_id if i == 0 else None,
                        status="completed",
                        started_at=now + timedelta(seconds=i),
                        updated_at=now + timedelta(seconds=i),
                        extra_metadata={
                            "agent_id": "historical-agent",
                            "accepted_request": {"request": {"automated": True}},
                        }
                        if i == 0
                        else {},
                    )
                    for i in range(501)
                ],
            ]
        )
        await session.commit()
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = lambda: principal
    path = f"/conversations/{conversation_id}/timeline"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with bound_scope_partition("partition-a"):
                response = await client.get(path)
                assert response.status_code == 200
                original_input = next(m for m in response.json()["messages"] if m["id"] == input_id)
                assert original_input["role"] == input_role
                assert original_input["content"] == ("Hello" if input_role == "user" else "Automation triggered")
                snapshot = await conversation_streams._build_conversation_stream_snapshot(
                    conversation_id, principal.user_id
                )
                snapshot_input = next(m for m in snapshot["messages"] if m["id"] == input_id)
                assert snapshot_input == original_input
                reply = next(m for m in response.json()["messages"] if m["role"] == "assistant")
                assert reply["content"] == "Historical reply"
                assert reply["metadata"]["agent_id"] == "historical-agent"
                denied = await client.get(path, params={"scope": "tenant"})
                assert denied.status_code == 403
            with bound_scope_partition("partition-b"):
                denied = await client.get(path)
                assert denied.status_code == 404
                assert denied.json() == {"detail": "Conversation not found"}
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE conversation_grants SET revoked_at = :now WHERE id = :id"),
                    {"now": now, "id": grant_id},
                )
                await session.commit()
            with bound_scope_partition("partition-a"):
                denied = await client.get(path)
                assert denied.status_code == 404
                assert denied.json() == {"detail": "Conversation not found"}
            assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


async def test_recovery_stream_closes_before_next_snapshot_after_viewer_revocation(processing_tenant, monkeypatch):
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from tests.fixtures.principals import canonical_test_user_id

    owner, viewer = (canonical_test_user_id(name) for name in ("stream-owner", "stream-viewer"))
    row = await ConversationService.create_conversation(owner_user_id=owner)
    grant = await ConversationService.upsert_grant(
        conversation_id=row.id, grantee_type="user", grantee_id=viewer, access_level="viewer"
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ConversationPart(
                id=uuid4().hex,
                conversation_id=row.id,
                part_type="tool_request",
                seq=1,
                call_id=uuid4().hex,
                tool_name="read",
                status="running",
            )
        )
    from unittest.mock import AsyncMock

    # Every stream snapshot reads its recovery source once; nothing else on the stream path does.
    source_reads = AsyncMock(wraps=conversation_streams.get_conversation_recovery_source)
    monkeypatch.setattr(conversation_streams, "get_conversation_recovery_source", source_reads)
    snapshot = await conversation_streams._build_conversation_stream_snapshot(row.id, viewer)
    polls = 0

    async def wait_for_update(*_args, **_kwargs):
        nonlocal polls
        polls += 1
        if polls == 2:
            assert await ConversationService.revoke_grant(row.id, grant.id)
            await SystemEventStore.add_system_event_part(row.id, "Next change", uuid4().hex)
        elif polls > 2:
            pytest.fail("The stream kept polling after revocation")

    monkeypatch.setattr(conversation_streams, "wait_for_conversation_stream_change", wait_for_update)
    stream = conversation_streams._conversation_stream_events(
        row.id, viewer, tenant_id=processing_tenant, poll_interval=0.01, initial_snapshot=snapshot
    )
    try:
        async with asyncio.timeout(5):
            first = await anext(stream)
            assert first["type"] == "conversation_snapshot" and first["content"]["is_active"]
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        assert polls == 2
        assert source_reads.await_count == 1
    finally:
        await stream.aclose()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == row.id))
