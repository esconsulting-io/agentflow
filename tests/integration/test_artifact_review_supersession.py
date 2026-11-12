"""An explicit revision retires its predecessor review without changing history."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from framework.artifacts import Artifact
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactInstance, ArtifactModel, Conversation
from framework.services.artifact_review_markers import artifact_review_marker_projection

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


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


async def test_revision_preserves_history_and_only_retires_its_predecessor(review_store):
    db, projection, draft, conversation_ids = review_store
    original, unrelated, replacement = (draft(subject) for subject in ("Original", "Independent", "Revision"))
    for artifact in (original, unrelated):
        await db.create_artifact(artifact, review_marker_projection=projection)

    await db.create_artifact_with_system_events(
        replacement, [], review_marker_projection=projection, supersedes_artifact_id=original.id
    )
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "resolved"
    assert markers[original.id].value["superseded_by_artifact_ids"] == [replacement.id]
    assert markers[replacement.id].state == markers[unrelated.id].state == "active"
    persisted_original = await db.get_artifact(original.id)
    assert persisted_original is not None and persisted_original.content == original.content
    assert persisted_original.state == original.state

    await db.update_artifact_state(original.id, {"viewed": True}, review_marker_projection=projection)
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "resolved"
    assert markers[replacement.id].state == markers[unrelated.id].state == "active"


@pytest.mark.parametrize("stream_status", ["in_progress", "executing", "error", "cancelled"])
async def test_unusable_replacement_leaves_original_review_active(review_store, stream_status):
    db, projection, draft, conversation_ids = review_store
    original, replacement = draft("Original"), draft("Revision")
    replacement.state = {"stream_status": stream_status}
    await db.create_artifact(original, review_marker_projection=projection)
    await db.create_artifact(replacement, review_marker_projection=projection, supersedes_artifact_id=original.id)
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "active"


@pytest.mark.parametrize("reference", ["missing", "other_conversation", "other_type", "self", "malformed"])
async def test_invalid_predecessor_rolls_back_replacement_and_review_changes(review_store, reference):
    db, projection, draft, conversation_ids = review_store
    original, replacement = draft("Original"), draft("Revision")
    if reference == "other_conversation":
        original.conversation_id = conversation_ids[1]
    await db.create_artifact(original, review_marker_projection=projection)
    predecessor_id = original.id
    if reference == "missing":
        predecessor_id = "art_" + uuid.uuid4().hex[:12]
    elif reference == "self":
        predecessor_id = replacement.id
    elif reference == "malformed":
        predecessor_id = "not-an-artifact"
    elif reference == "other_type":
        async with db.async_session_factory() as session:
            await session.execute(
                ArtifactInstance.__table__.update()
                .where(ArtifactInstance.id == original.id)
                .values(artifact_type="other")
            )
            await session.commit()

    with pytest.raises(ValueError, match="[Ss]upersede|supersede itself"):
        await db.create_artifact_with_system_events(
            replacement, [], review_marker_projection=projection, supersedes_artifact_id=predecessor_id
        )
    assert await db.get_artifact(replacement.id) is None
    markers = await db.list_conversation_markers(original.conversation_id)
    assert [(marker.source_id, marker.state) for marker in markers] == [(original.id, "active")]


async def test_stream_completion_retires_predecessor_in_its_write_transaction(review_store):
    db, projection, draft, conversation_ids = review_store
    original, replacement = draft("Original"), draft("Partial")
    replacement.state = {"stream_status": "in_progress"}
    for artifact in (original, replacement):
        await db.create_artifact(artifact, review_marker_projection=projection)

    await db.update_artifact_content_state_with_system_events(
        replacement.id,
        {"subject": "Completed revision"},
        {"stream_status": "complete"},
        "part_revision",
        review_marker_projection=projection,
        supersedes_artifact_id=original.id,
    )
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "resolved"
    assert markers[replacement.id].state == "active"
    persisted = await db.get_artifact(replacement.id)
    assert persisted is not None and persisted.content == {"subject": "Completed revision"}


@pytest.mark.parametrize("was_active", [True, False])
async def test_rejected_completed_revision_restores_only_previously_active_review(review_store, was_active):
    db, projection, draft, conversation_ids = review_store
    original, replacement = draft("Original"), draft("Revision")
    await db.create_artifact(original, review_marker_projection=projection)
    if not was_active:
        await db.update_artifact_state(original.id, {"sent": True}, review_marker_projection=projection)
    await db.create_artifact(replacement, review_marker_projection=projection, supersedes_artifact_id=original.id)

    await db.update_artifact_state(replacement.id, {"stream_status": "error"}, review_marker_projection=projection)

    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == ("active" if was_active else "resolved")
    assert "superseded_by_artifact_ids" not in markers[original.id].value
    assert markers[replacement.id].state == "resolved"


async def test_rejecting_one_of_two_revisions_keeps_original_review_retired(review_store):
    db, projection, draft, conversation_ids = review_store
    original, first, second = (draft(subject) for subject in ("Original", "First variant", "Second variant"))
    await db.create_artifact(original, review_marker_projection=projection)
    for replacement in (first, second):
        await db.create_artifact(replacement, review_marker_projection=projection, supersedes_artifact_id=original.id)

    await db.update_artifact_state(second.id, {"stream_status": "error"}, review_marker_projection=projection)
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "resolved"
    assert markers[original.id].value["superseded_by_artifact_ids"] == [first.id]
    assert markers[first.id].state == "active"

    await db.update_artifact_state(first.id, {"stream_status": "error"}, review_marker_projection=projection)
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "active"
    assert "superseded_by_artifact_ids" not in markers[original.id].value


@pytest.mark.parametrize("reject_replacement", [False, True])
async def test_revision_lifecycle_does_not_deadlock_with_predecessor_interaction(
    review_store, monkeypatch, reject_replacement, caplog
):
    db, projection, draft, _ = review_store
    original, replacement = draft("Original"), draft("Revision")
    await db.create_artifact(original, review_marker_projection=projection)
    if reject_replacement:
        await db.create_artifact(replacement, review_marker_projection=projection, supersedes_artifact_id=original.id)
    holds_conversation, holds_predecessor = asyncio.Event(), asyncio.Event()
    bump = db._bump_conversation_activity_for_artifact
    lifecycle_name = (
        "_restore_superseded_artifact_review" if reject_replacement else "_resolve_superseded_artifact_review"
    )
    lifecycle = getattr(db, lifecycle_name)

    async def synchronized_bump(session, conversation_id):
        if asyncio.current_task().get_name() == "predecessor-interaction":
            holds_predecessor.set()
            await holds_conversation.wait()
        return await bump(session, conversation_id)

    async def synchronized_lifecycle(*args):
        if asyncio.current_task().get_name() == "replacement-lifecycle":
            holds_conversation.set()
            await holds_predecessor.wait()
        return await lifecycle(*args)

    monkeypatch.setattr(db, "_bump_conversation_activity_for_artifact", synchronized_bump)
    monkeypatch.setattr(db, lifecycle_name, synchronized_lifecycle)
    if reject_replacement:
        operation = db.update_artifact_state(
            replacement.id, {"stream_status": "error"}, review_marker_projection=projection
        )
    else:
        operation = db.create_artifact(
            replacement, review_marker_projection=projection, supersedes_artifact_id=original.id
        )
    completion = asyncio.create_task(operation, name="replacement-lifecycle")
    interaction = asyncio.create_task(
        db.update_artifact_state(original.id, {"viewed": True}, review_marker_projection=projection),
        name="predecessor-interaction",
    )
    activity_logger = logging.getLogger("agent_framework")
    activity_logger.addHandler(caplog.handler)
    try:
        await asyncio.wait_for(asyncio.gather(completion, interaction), timeout=10)
    finally:
        activity_logger.removeHandler(caplog.handler)
    persisted_original = await db.get_artifact(original.id)
    assert persisted_original.state["viewed"] is True
    assert "Failed to bump conversation activity" not in caplog.text


@pytest.mark.parametrize("rejection_order", [(0, 1), (1, 0)])
async def test_rejected_revision_chain_keeps_ancestors_retired_until_no_revision_survives(
    review_store, rejection_order
):
    db, projection, draft, conversation_ids = review_store
    original, first, second = (draft(subject) for subject in ("Original", "Revision", "Later revision"))
    await db.create_artifact(original, review_marker_projection=projection)
    await db.create_artifact(first, review_marker_projection=projection, supersedes_artifact_id=original.id)
    await db.create_artifact(second, review_marker_projection=projection, supersedes_artifact_id=first.id)
    revisions = (first, second)
    await db.update_artifact_state(
        revisions[rejection_order[0]].id, {"stream_status": "error"}, review_marker_projection=projection
    )
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "resolved"
    await db.update_artifact_state(
        revisions[rejection_order[1]].id, {"stream_status": "error"}, review_marker_projection=projection
    )
    markers = {marker.source_id: marker for marker in await db.list_conversation_markers(conversation_ids[0])}
    assert markers[original.id].state == "active"
    assert markers[first.id].state == markers[second.id].state == "resolved"
