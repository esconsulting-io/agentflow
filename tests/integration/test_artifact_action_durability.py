"""Accepted artifact actions and their agent follow-ups share one durable commit."""

import asyncio
import json
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core import outbox_service
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.artifacts.context_writer import build_artifact_action_event_payload
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactContentConflict, ArtifactReviewMarkerProjection
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    ArtifactModel,
    Conversation,
    ConversationPart,
    PersistenceOutbox,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_action_follow_up_is_atomic_idempotent_and_snapshot_guarded(monkeypatch):
    db = await get_database()
    suffix = uuid.uuid4().hex[:12]
    artifact_id, conversation_id, type_name = f"art_{suffix}", f"conv_{suffix}", f"form_{suffix}"
    handler_name = f"form_test_{suffix}"

    async def handler(_payload):
        raise AssertionError("The durable outbox is inspected before worker execution")

    monkeypatch.setitem(outbox_service._handlers, handler_name, handler)
    # Inline application is an optimization; its failure cannot undo an accepted response.
    monkeypatch.setattr(
        outbox_service, "schedule_outbox_apply", Mock(side_effect=RuntimeError("worker wake unavailable"))
    )

    async with db.async_session_factory() as session:
        catalog = ArtifactModel(id=uuid.uuid4(), name=type_name, description="Owned form fixture", label="Review")
        session.add(catalog)
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Owned form durability fixture"))
        await session.flush()
        instance = ArtifactInstance(
            id=artifact_id,
            conversation_id=conversation_id,
            artifact_type=type_name,
            content={"initial_summary": ""},
            state={"stream_status": "complete"},
        )
        session.add(instance)
        await session.commit()
        await session.refresh(catalog)
        await session.refresh(instance)
        reviewed_revision = instance.updated_at.isoformat()
        projection = ArtifactReviewMarkerProjection(
            artifact_type=type_name,
            catalog_updated_at=catalog.updated_at,
            review_resolves_on=frozenset(),
            projector=None,
        )

    def event(event_id):
        return build_artifact_action_event_payload(
            artifact_id=artifact_id,
            artifact_type=type_name,
            label="Review",
            action_name="form_submitted",
            timestamp=None,
            summary=json.dumps({"response": "Café, North\nKeep this exact"}),
            unique_suffix=event_id,
        )

    async def submit(event_id, revision=reviewed_revision):
        return await ArtifactStore(db).upsert_artifact_action_and_project_review_marker(
            conversation_id=conversation_id,
            system_event=event(event_id),
            artifact_id=artifact_id,
            action_name="form_submitted",
            event_limit=200,
            review_marker_projection=projection,
            expected_updated_at=revision,
            outbox_intent=(handler_name, {"artifact_id": artifact_id, "event_id": event_id}),
        )

    # Two deliveries of one client intent produce one response and one follow-up.
    assert sorted(await asyncio.gather(submit("accepted"), submit("accepted"))) == [False, True]
    assert await submit("accepted", "an older snapshot") is False
    saved = await ConversationPartReadStore(db).get_conversation_part(
        event("accepted")["part_id"], conversation_id=conversation_id
    )
    assert saved.content == event("accepted")["content"]
    async with db.async_session_factory() as session:
        intents = (
            await session.scalars(sa.select(PersistenceOutbox).where(PersistenceOutbox.handler == handler_name))
        ).all()
        assert [intent.payload for intent in intents] == [{"artifact_id": artifact_id, "event_id": "accepted"}]

    # Rewriting conversation history does not undo an accepted client intent.
    # Its receipt can leave the visible transcript without permitting another follow-up.
    from agentflow_core.utils.datetime_utils import utc_now_aware

    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(ConversationPart)
            .where(ConversationPart.id == event("accepted")["part_id"])
            .values(replaced_at=utc_now_aware())
        )
        await session.commit()
    assert await submit("accepted", "an older snapshot") is False
    archived_receipt = await ConversationPartReadStore(db).get_conversation_part(
        event("accepted")["part_id"], conversation_id=conversation_id
    )
    assert archived_receipt.replaced_at is not None
    assert archived_receipt.content == event("accepted")["content"]

    # A newly attempted response cannot use a superseded artifact view.
    await ArtifactStore(db).update_artifact_content_with_system_events(
        artifact_id,
        {"initial_summary": "Changed by the agent"},
        "owned_test_revision",
        review_marker_projection=projection,
    )
    with pytest.raises(ArtifactContentConflict, match="artifact changed"):
        await submit("stale")

    latest = await ArtifactReadStore(db).get_artifact(artifact_id)
    async with db.async_session_factory() as session:
        replay_before = await session.scalar(
            sa.select(Conversation.replay_version).where(Conversation.id == conversation_id)
        )

    async def unavailable_outbox(*_args):
        raise RuntimeError("outbox insert unavailable")

    monkeypatch.setattr(outbox_service, "enqueue_outbox_in_session", unavailable_outbox)
    with pytest.raises(RuntimeError, match="outbox insert unavailable"):
        await submit("not_accepted", latest.updated_at.isoformat())

    async with db.async_session_factory() as session:
        events = await session.scalar(
            sa.select(sa.func.count())
            .select_from(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.part_type == "system_event",
            )
        )
        assert events == 1
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(PersistenceOutbox)
                .where(PersistenceOutbox.handler == handler_name)
            )
            == 1
        )
        assert (
            await session.scalar(sa.select(Conversation.replay_version).where(Conversation.id == conversation_id))
            == replay_before
        )
    assert (
        await ConversationPartReadStore(db).get_conversation_part(
            event("stale")["part_id"], conversation_id=conversation_id
        )
        is None
    )
    assert (
        await ConversationPartReadStore(db).get_conversation_part(
            event("not_accepted")["part_id"], conversation_id=conversation_id
        )
        is None
    )


async def test_content_snapshot_guard_serializes_competing_board_edits():
    """Two editors of the same snapshot cannot overwrite each other's card data."""
    from agentflow_core.database.base import ArtifactCatalogChangedError
    from agentflow_core.exceptions import OptimisticLockError
    from agentflow_core.utils.datetime_utils import utc_now_naive

    db = await get_database()
    suffix = uuid.uuid4().hex[:12]
    artifact_id, conversation_id, type_name = f"art_{suffix}", f"conv_{suffix}", f"board_{suffix}"
    original = {"cards": [{"id": "visible", "column": "todo"}, {"id": "filtered_out", "column": "doing"}]}
    async with db.async_session_factory() as session:
        catalog = ArtifactModel(id=uuid.uuid4(), name=type_name, description="Owned board fixture", label="Board")
        session.add(catalog)
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Owned board snapshot fixture"))
        await session.flush()
        instance = ArtifactInstance(
            id=artifact_id, conversation_id=conversation_id, artifact_type=type_name, content=original, state={}
        )
        session.add(instance)
        await session.commit()
        await session.refresh(catalog)
        await session.refresh(instance)
        revision = instance.updated_at.isoformat()
        projection = ArtifactReviewMarkerProjection(
            artifact_type=type_name,
            catalog_updated_at=catalog.updated_at,
            review_resolves_on=frozenset(),
            projector=None,
        )
    changes = [{"cards": [{"id": "visible", "column": lane}, original["cards"][1]]} for lane in ("done", "review")]

    async def save(content, snapshot=revision):
        return await ArtifactStore(db).update_artifact_content_with_system_events(
            artifact_id,
            content,
            "owned_board_editor",
            expected_updated_at=snapshot,
            review_marker_projection=projection,
        )

    # Either editor may win; only that editor's exact dataset may persist.
    outcomes = await asyncio.gather(*(save(content) for content in changes), return_exceptions=True)
    winners = [index for index, result in enumerate(outcomes) if not isinstance(result, BaseException)]
    assert len(winners) == 1
    loser = outcomes[1 - winners[0]]
    assert isinstance(loser, OptimisticLockError)
    assert str(loser) == "This artifact changed. Refresh it before editing."
    saved = await ArtifactReadStore(db).get_artifact(artifact_id)
    assert saved.content == changes[winners[0]]
    with pytest.raises(OptimisticLockError, match="This artifact changed"):
        await save(original)
    assert (await ArtifactReadStore(db).get_artifact(artifact_id)).content == saved.content

    # A catalog edit after validation must also abort the write, even with fresh content.
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(ArtifactModel)
            .where(ArtifactModel.name == type_name)
            .values(updated_at=utc_now_naive(), label="Revised board")
        )
        await session.commit()
    with pytest.raises(ArtifactCatalogChangedError):
        await save(original, saved.updated_at.isoformat())
    assert (await ArtifactReadStore(db).get_artifact(artifact_id)).content == saved.content
