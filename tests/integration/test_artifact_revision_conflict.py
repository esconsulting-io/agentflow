"""Real row-lock proof that competing artifact revisions cannot overwrite each other."""

import asyncio
import uuid

import pytest

from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactContentConflict, ArtifactReviewMarkerProjection
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel, Conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_two_writers_of_the_same_snapshot_commit_exactly_one_revision():
    db = await get_database()
    suffix = uuid.uuid4().hex[:12]
    artifact_id, conversation_id, type_name = f"art_{suffix}", f"conv_{suffix}", f"revision_{suffix}"
    original = {"title": "Original", "description": "Preserve café — evidence", "flag": True}
    async with db.async_session_factory() as session:
        catalog = ArtifactModel(id=uuid.uuid4(), name=type_name, description="CAS fixture", label="CAS fixture")
        session.add(catalog)
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Owned revision fixture"))
        await session.flush()
        session.add(
            ArtifactInstance(
                id=artifact_id,
                conversation_id=conversation_id,
                artifact_type=type_name,
                content=original,
                state={"stream_status": "complete"},
            )
        )
        await session.commit()
        await session.refresh(catalog)
        projection = ArtifactReviewMarkerProjection(
            artifact_type=type_name,
            catalog_updated_at=catalog.updated_at,
            review_resolves_on=frozenset(),
            projector=None,
        )

    async def revise(title):
        return await ArtifactStore(db).update_artifact_content_state_with_system_events(
            artifact_id,
            {**original, "title": title},
            {"stream_status": "complete"},
            f"part_{title}",
            expected_content_hash=canonical_json_hash(original),
            review_marker_projection=projection,
        )

    outcomes = await asyncio.gather(revise("Alpha"), revise("Beta"), return_exceptions=True)
    successes = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
    failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ArtifactContentConflict)
    saved = await ArtifactReadStore(db).get_artifact(artifact_id)
    assert saved.content == successes[0].content
    assert saved.content == {**original, "title": successes[0].content["title"]}
    assert saved.updated_by_part_id == f"part_{saved.content['title']}"
    typed_revision = await ArtifactStore(db).update_artifact_content_state_with_system_events(
        artifact_id,
        {**saved.content, "flag": 1},
        {"stream_status": "complete"},
        "part_scalar",
        expected_content_hash=canonical_json_hash(saved.content),
        review_marker_projection=projection,
    )
    assert type(typed_revision.content["flag"]) is int
    assert typed_revision.updated_by_part_id == "part_scalar"
    assert canonical_json_hash(typed_revision.content) != canonical_json_hash(saved.content)
