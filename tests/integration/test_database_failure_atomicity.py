"""Required metadata/cursor write failures must abort their enclosing product operation."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from agentflow_core.artifacts import Artifact
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.migration_models import ArtifactModel, Conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.parametrize("operation", ["metadata", "artifact_state"])
async def test_required_conversation_update_failure_propagates_and_preserves_prior_state(processing_tenant, operation):
    db = await get_database()
    conversation_id = uuid4().hex
    artifact_id = "art_" + uuid4().hex
    async with get_async_session() as session:
        session.add(Conversation(id=conversation_id, origin_type="user_chat", extra_metadata={"existing": 1}))
        if operation == "artifact_state":
            artifact_type = "failure_" + uuid4().hex[:12]
            catalog_id, catalog_time = uuid4(), datetime(2026, 11, 28, tzinfo=timezone.utc)
            session.add(
                ArtifactModel(
                    id=catalog_id,
                    name=artifact_type,
                    description="Failure fixture",
                    label="Draft",
                    requires_review=False,
                    updated_at=catalog_time,
                )
            )
        await session.commit()
    if operation == "artifact_state":
        projection = artifact_review_marker_projection(
            Artifact(
                id=str(catalog_id),
                name=artifact_type,
                label="Draft",
                description="Failure fixture",
                icon="artifact",
                body="",
                default_status="",
                in_progress_status="",
                requires_review=False,
                updated_at=catalog_time,
            )
        )
        await ArtifactStore(db).create_artifact(
            ArtifactData(
                id=artifact_id,
                conversation_id=conversation_id,
                artifact_type=artifact_type,
                content={"title": "preserved"},
                state={"viewed": False},
            ),
            review_marker_projection=projection,
        )

    def fail_conversation_update(_connection, _cursor, statement, parameters, _context, _many):
        # Execute a normal failing SQL statement at the required cursor-write boundary, inside the real transaction.
        return statement.replace("UPDATE conversations", "UPDATE data14_missing_conversations"), parameters

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_conversation_update, retval=True)
    try:
        with pytest.raises(DBAPIError):
            if operation == "metadata":
                await ConversationStore(db).merge_conversation_metadata(
                    conversation_id, {"new": 2}, preserve_existing=True
                )
            else:
                await ArtifactStore(db).update_artifact_state(
                    artifact_id, {"viewed": True}, review_marker_projection=projection
                )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_conversation_update)
    assert db.engine.pool.checkedout() == 0
    async with get_async_session() as session:
        persisted = await session.get(Conversation, conversation_id)
        assert persisted.extra_metadata == {"existing": 1}
    if operation == "artifact_state":
        assert (await ArtifactReadStore(db).get_artifact(artifact_id)).state == {"viewed": False}
    else:
        await ConversationStore(db).merge_conversation_metadata(conversation_id, {"new": 2}, preserve_existing=True)
        async with get_async_session() as session:
            assert (await session.get(Conversation, conversation_id)).extra_metadata == {"existing": 1, "new": 2}
