"""Approval resolution remains visible when its original event stream is gone."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.database.base import ApprovalArtifactPersistenceProjection, ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_recovery import ConversationStreamStore
from agentflow_core.database.migration_models import ArtifactInstance, Conversation, ConversationMarker, ConversationRun
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.models.approval_models import ApprovalStatus

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize(
    "status",
    [
        ApprovalStatus.APPROVED,
        ApprovalStatus.DENIED,
        ApprovalStatus.TIMEOUT,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.ORPHANED,
    ],
)
@pytest.mark.parametrize("repair_existing", [False, True])
async def test_terminal_approval_clears_attention_and_hydrates_outcome_and_wait_time(
    processing_tenant, monkeypatch, status, repair_existing
):
    db = await get_database()
    conversation_id, request_id, marker_id, owner = (str(uuid4()) for _ in range(4))
    now = datetime.now(timezone.utc)
    run_id = str(uuid4()) if status == ApprovalStatus.ORPHANED and not repair_existing else None
    approval_content = {
        "tool_id": "search",
        "tool_name": "search",
        "arguments": {},
        "description": None,
        "user_id": owner,
        "agent_name": None,
        "call_id": "tool",
        "timestamp": now.isoformat(),
        "timeout_seconds": 30,
        "expires_at": (now + timedelta(seconds=30)).isoformat(),
    }
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id, origin_type="user_chat", owner_user_id=owner, title="Approval projection QA"
            )
        )
        await session.flush()
        if run_id is not None:
            session.add(
                ConversationRun(
                    id=run_id,
                    conversation_id=conversation_id,
                    root_call_id="root",
                    user_id=owner,
                    status="waiting_for_user",
                )
            )
            await session.flush()
        session.add_all(
            [
                ArtifactInstance(
                    id=request_id,
                    conversation_id=conversation_id,
                    artifact_type="approval_request",
                    content=approval_content,
                    state={
                        "status": status.value,
                        "escalated": False,
                        "reason": "QA resolution",
                        "response_time_seconds": 21600.0,
                        "responded_at": (now + timedelta(seconds=1.25)).isoformat(),
                    }
                    if repair_existing
                    else {"status": "pending", "escalated": False},
                    created_by_part_id="tool",
                ),
                ConversationMarker(
                    id=marker_id,
                    conversation_id=conversation_id,
                    user_id=owner,
                    kind="needs_approval",
                    state="active",
                    source_type="approval_request",
                    source_id=request_id,
                    value={"run_id": run_id, "call_id": "tool"},
                ),
            ]
        )
        await session.commit()

    pending_id, pending_marker_id = str(uuid4()), str(uuid4())
    async with db.async_session_factory() as session:
        session.add_all(
            [
                ArtifactInstance(
                    id=pending_id,
                    conversation_id=conversation_id,
                    artifact_type="approval_request",
                    content=approval_content,
                    state={"status": "pending", "escalated": False},
                ),
                ConversationMarker(
                    id=pending_marker_id,
                    conversation_id=conversation_id,
                    user_id=owner,
                    kind="needs_approval",
                    state="active",
                    source_type="approval_request",
                    source_id=pending_id,
                    value={"run_id": None, "call_id": "live-tool"},
                ),
            ]
        )
        await session.commit()
    change_token_before = await ConversationStreamStore(db).get_conversation_stream_change_token(conversation_id)
    # Marker polling must observe resolution even when the application clock lags PostgreSQL.
    monkeypatch.setattr(
        "agentflow_core.database.conversation_part_queries.utc_now_aware", lambda: now - timedelta(minutes=1)
    )
    if repair_existing:
        assert await ArtifactService.resolve_terminal_approval_markers() == 1
    else:
        _, _, matched = await ArtifactStore(db).update_artifact_state_if_matches(
            request_id,
            {
                "status": status.value,
                "escalated": False,
                "reason": "QA resolution",
                "response_time_seconds": 21600.0,
                "responded_at": now.isoformat(),
            },
            {"status": "pending"},
            review_marker_projection=ApprovalArtifactPersistenceProjection(artifact_type="approval_request"),
        )
        assert matched is True
    change_token_after = await ConversationStreamStore(db).get_conversation_stream_change_token(conversation_id)
    assert change_token_after != change_token_before
    assert await ArtifactService.resolve_terminal_approval_markers() == 0
    async with db.async_session_factory() as session:
        marker = await session.scalar(select(ConversationMarker).where(ConversationMarker.id == marker_id))
        assert marker.state == "resolved"
        assert marker.resolved_at is not None
        pending = await session.scalar(select(ConversationMarker).where(ConversationMarker.id == pending_marker_id))
        assert pending.state == "active"

    states = await ArtifactService.list_approval_timeline_states(conversation_id)
    parts = [
        ConversationPartData(
            id="user", conversation_id=conversation_id, part_type="user", seq=0, content="Search", started_at=now
        ),
        ConversationPartData(
            id="root",
            conversation_id=conversation_id,
            part_type="agent_text",
            seq=1,
            content="Checking",
            call_id="root",
            started_at=now,
        ),
        ConversationPartData(
            id="tool",
            conversation_id=conversation_id,
            part_type="tool_request",
            seq=2,
            call_id="tool",
            parent_call_id="root",
            root_call_id="root",
            tool_name="search",
            status="running",
            started_at=now,
        ),
        ConversationPartData(
            id="approval",
            conversation_id=conversation_id,
            part_type="agent_text",
            seq=3,
            content="",
            call_id="tool",
            parent_call_id="tool",
            root_call_id="root",
            started_at=now,
            extra_metadata={
                "interaction_event_type": "approval_required",
                "interaction_payload": {"id": request_id, "tool_name": "search"},
            },
        ),
    ]
    metric = SimpleNamespace(
        id="metric",
        call_id="root",
        conversation_id=conversation_id,
        total_cost=0.0,
        duration_ms=1,
        timestamp=now,
        custom_metrics={
            "primary_model": "openai/gpt-5.4",
            "primary_total_tokens": 1,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.0,
        },
    )
    runs = await conversation_run_store(db).list_conversation_runs(conversation_id)
    if run_id is not None:
        assert len(runs) == 1
        assert runs[0].status == "failed"
        assert runs[0].completed_at is not None
        assert runs[0].error_info["error_type"] == "APPROVAL_ORPHANED"
    messages = TimelineBuilder(parts, [metric], approval_states=states, runs=runs).build()
    approval_events = [
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event["type"] == "approval_required"
    ]
    assert len(approval_events) == 1
    assert approval_events[0]["metadata"]["approval_status"] == status.value
    if status == ApprovalStatus.ORPHANED:
        assert "approval_wait_ms" not in approval_events[0]["metadata"]
    else:
        expected = 30000 if status == ApprovalStatus.TIMEOUT else 1250 if repair_existing else 0
        assert approval_events[0]["metadata"]["approval_wait_ms"] == expected
