"""Editing an artifact type's review fields reprojects every marker of the type in a bounded number of statements."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select

from agentflow_core.artifacts import Artifact
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.migration_models import ArtifactModel, Conversation, ConversationPart
from tests.utils import catalog_writes
from tests.utils.catalog_writes import CatalogWrites

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest_asyncio.fixture
async def review_type(requires_database):
    db = await get_database()
    catalog_id = uuid.uuid4()
    artifact_type = "reproject_" + uuid.uuid4().hex[:12]
    conversation_ids: list[str] = []
    async with db.async_session_factory() as session:
        session.add(
            ArtifactModel(
                id=catalog_id,
                name=artifact_type,
                description="Reprojection fixture",
                label="Email",
                requires_review=True,
                review_resolves_on=["sent"],
                updated_at=datetime(2026, 1, 1),
            )
        )
        await session.commit()
        catalog_time = await session.scalar(select(ArtifactModel.updated_at).where(ArtifactModel.id == catalog_id))
    spec = Artifact(
        id=str(catalog_id),
        name=artifact_type,
        label="Email",
        description="Reprojection fixture",
        icon="email",
        body="",
        default_status="Draft",
        in_progress_status="",
        requires_review=True,
        review_resolves_on=("sent",),
        summarizer_name="draft_email",
        updated_at=catalog_time,
    )

    async def add_reviews(count: int) -> list[ArtifactData]:
        ids = ["conv_" + uuid.uuid4().hex[:12] for _ in range(count)]
        conversation_ids.extend(ids)
        async with db.async_session_factory() as session:
            session.add_all([Conversation(id=value, origin_type="user_chat") for value in ids])
            await session.commit()
            label, updated_at = (
                await session.execute(
                    select(ArtifactModel.label, ArtifactModel.updated_at).where(ArtifactModel.id == catalog_id)
                )
            ).one()
        current = replace(spec, label=label, updated_at=updated_at)
        artifacts = []
        for conversation_id in ids:
            artifact = ArtifactData(
                id="art_" + uuid.uuid4().hex[:12],
                conversation_id=conversation_id,
                artifact_type=artifact_type,
                content={"subject": f"Draft {conversation_id}"},
                state={"stream_status": "complete"},
            )
            await ArtifactStore(db).create_artifact(
                artifact, review_marker_projection=artifact_review_marker_projection(current)
            )
            artifacts.append(artifact)
        return artifacts

    try:
        yield db, spec, catalog_id, add_reviews
    finally:
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            await session.execute(delete(ArtifactModel).where(ArtifactModel.id == catalog_id))
            await session.commit()


async def _relabel(db, spec: Artifact, catalog_id: uuid.UUID, label: str) -> tuple[int, list[set[str]]]:
    """Rename the type through the catalog write path; return its statement count and the woken conversations."""
    statements = 0
    woken: list[set[str]] = []

    def count(*_args: Any) -> None:
        nonlocal statements
        statements += 1

    async def capture(conversation_ids) -> None:
        woken.append(set(conversation_ids))

    def projection(row: dict[str, Any]):
        updated = replace(spec, label=row["label"], updated_at=row["updated_at"])
        return artifact_review_marker_projection(updated, allow_missing_resolved=True)

    engine = db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    original_notify = catalog_writes.notify_conversation_streams_changed
    catalog_writes.notify_conversation_streams_changed = capture
    try:
        await CatalogWrites(db).update_db_artifact(str(catalog_id), spec.name, projection, label=label)
    finally:
        catalog_writes.notify_conversation_streams_changed = original_notify
        event.remove(engine, "before_cursor_execute", count)
    return statements, woken


async def test_reprojection_statement_count_does_not_grow_with_artifacts(review_type) -> None:
    db, spec, catalog_id, add_reviews = review_type

    few = await add_reviews(2)
    few_statements, few_woken = await _relabel(db, spec, catalog_id, "Message")
    many = few + await add_reviews(8)
    many_statements, many_woken = await _relabel(db, spec, catalog_id, "Note")

    assert many_statements == few_statements
    assert few_woken == [{artifact.conversation_id for artifact in few}]
    assert many_woken == [{artifact.conversation_id for artifact in many}]
    for artifact in many:
        [marker] = await ConversationMarkerStore(db).list_conversation_markers(artifact.conversation_id)
        assert (marker.state, marker.value["label"]) == ("active", "Note")


async def test_reprojection_resolves_reviews_whose_current_version_was_sent(review_type) -> None:
    db, spec, catalog_id, add_reviews = review_type
    sent, pending = await add_reviews(2)
    async with db.async_session_factory() as session:
        session.add(
            ConversationPart(
                id="part_" + uuid.uuid4().hex[:12],
                conversation_id=sent.conversation_id,
                part_type="system_event",
                seq=1,
                started_at=datetime(2099, 1, 1),
                extra_metadata={"artifact_id": sent.id, "trigger_type": "artifact_action", "artifact_action": "sent"},
            )
        )
        await session.commit()

    await _relabel(db, spec, catalog_id, "Message")

    [sent_marker] = await ConversationMarkerStore(db).list_conversation_markers(sent.conversation_id)
    [pending_marker] = await ConversationMarkerStore(db).list_conversation_markers(pending.conversation_id)
    assert sent_marker.state == "resolved"
    assert (pending_marker.state, pending_marker.value["label"]) == ("active", "Message")
