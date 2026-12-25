from __future__ import annotations

import asyncio
from datetime import datetime
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select

from agentflow_core.artifacts import Artifact
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.migration_models import ArtifactModel, Conversation

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest_asyncio.fixture
async def review_store(requires_database):
    db = await get_database()
    catalog_id = uuid.uuid4()
    artifact_type = "review_" + uuid.uuid4().hex[:12]
    conversation_ids = ["conv_" + uuid.uuid4().hex[:12] for _ in range(2)]
    async with db.async_session_factory() as session:
        session.add(
            ArtifactModel(
                id=catalog_id,
                name=artifact_type,
                description="Review fixture",
                label="Email",
                requires_review=True,
                review_resolves_on=["sent"],
                updated_at=datetime(2026, 1, 1),
            )
        )
        session.add_all([Conversation(id=value, origin_type="user_chat") for value in conversation_ids])
        await session.commit()
        catalog_time = await session.scalar(select(ArtifactModel.updated_at).where(ArtifactModel.id == catalog_id))
    spec = Artifact(
        id=str(catalog_id),
        name=artifact_type,
        label="Email",
        description="Review fixture",
        icon="email",
        body="",
        default_status="Draft",
        in_progress_status="",
        requires_review=True,
        review_resolves_on=("sent",),
        summarizer_name="draft_email",
        updated_at=catalog_time,
    )
    projection = artifact_review_marker_projection(spec)

    def draft(subject, *, conversation_id=conversation_ids[0], artifact_type=artifact_type):
        return ArtifactData(
            id="art_" + uuid.uuid4().hex[:12],
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content={"subject": subject},
            state={"stream_status": "complete"},
        )

    try:
        yield db, projection, draft, conversation_ids
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            await session.execute(delete(ArtifactModel).where(ArtifactModel.id == catalog_id))
            await session.commit()


@pytest.mark.parametrize("phase", ["SELECT", "UPDATE"])
@pytest.mark.parametrize("failure", [OSError, TimeoutError])
async def test_rejected_artifact_cleanup_continues_after_database_io_failure(review_store, phase, failure):
    db, projection, draft, conversation_ids = review_store
    artifacts = [draft(subject) for subject in ("First", "Unavailable", "Last")]
    for artifact in artifacts:
        await ArtifactStore(db).create_artifact(artifact, review_marker_projection=projection)
    failed_id = artifacts[1].id
    injected = False

    def fail_once(_connection, _cursor, statement, parameters, _context, _executemany):
        nonlocal injected
        if not injected and statement.startswith(phase) and failed_id in parameters:
            injected = True
            raise failure("rejected-artifact database I/O interrupted")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_once)
    try:
        await ArtifactService.supersede_streamed_artifacts([artifact.id for artifact in artifacts])
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_once)

    assert injected
    persisted = [await ArtifactReadStore(db).get_artifact(artifact.id) for artifact in artifacts]
    assert [artifact.state["stream_status"] for artifact in persisted] == ["error", "complete", "error"]
    assert [artifact.content for artifact in persisted] == [artifact.content for artifact in artifacts]
    markers = {
        marker.source_id: marker.state
        for marker in await ConversationMarkerStore(db).list_conversation_markers(conversation_ids[0])
    }
    assert markers[failed_id] == "active"
    assert all(markers.get(artifact.id) != "active" for artifact in (artifacts[0], artifacts[2]))

    await ArtifactService.supersede_streamed_artifacts([artifact.id for artifact in artifacts])
    retried = [await ArtifactReadStore(db).get_artifact(artifact.id) for artifact in artifacts]
    assert all(artifact.state["stream_status"] == "error" for artifact in retried)
    assert not any(
        marker.state == "active"
        for marker in await ConversationMarkerStore(db).list_conversation_markers(conversation_ids[0])
    )


@pytest.mark.parametrize(
    "failure", [asyncio.CancelledError(), OperationCancelled("artifact-cleanup")], ids=["task", "operation"]
)
async def test_rejected_artifact_cleanup_propagates_cancellation(review_store, failure):
    db, projection, draft, _ = review_store
    artifacts = [draft(subject) for subject in ("Cancelled", "Untouched")]
    for artifact in artifacts:
        await ArtifactStore(db).create_artifact(artifact, review_marker_projection=projection)

    def cancel_first(_connection, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("SELECT") and artifacts[0].id in parameters:
            raise failure

    event.listen(db.engine.sync_engine, "before_cursor_execute", cancel_first)
    try:
        with pytest.raises(type(failure)) as raised:
            await ArtifactService.supersede_streamed_artifacts([artifact.id for artifact in artifacts])
        assert raised.value is failure
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", cancel_first)
    persisted = [await ArtifactReadStore(db).get_artifact(artifact.id) for artifact in artifacts]
    assert all(artifact.state["stream_status"] == "complete" for artifact in persisted)
