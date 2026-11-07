from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import _artifact_response as artifact_response
from framework.database.base import ArtifactData

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


async def test_custom_instance_title_is_returned_without_changing_form_fields() -> None:
    title = "Alex Riviera Membership Freeze Form"
    artifact = ArtifactData(
        id="art_freeze",
        conversation_id="conv_freeze",
        artifact_type="custom_artifact_98705d6be83a40cb8ceafda448265210",
        content={"name": "Alex Riviera", "title": title, "reason": "Vacation"},
        state={},
    )
    response = await artifact_response.artifact_to_response(artifact)
    assert response.preview == {"title": title}
    assert response.content == artifact.content


async def test_untitled_saved_instances_use_catalog_label_without_a_schema_migration(monkeypatch) -> None:
    artifact_type = "custom_artifact_98705d6be83a40cb8ceafda448265210"
    artifacts = [
        ArtifactData(
            id=f"art_freeze_{index}",
            conversation_id="conv_freeze",
            artifact_type=artifact_type,
            content={"name": "Alex Riviera", "reason": "Vacation"},
            state={},
        )
        for index in range(2)
    ]
    db = object()
    monkeypatch.setattr(artifact_response, "get_database", AsyncMock(return_value=db))
    lookup = AsyncMock(return_value=SimpleNamespace(label="Membership Freeze Form"))
    monkeypatch.setattr(artifact_response, "get_artifact", lookup)

    responses = await artifact_response.artifacts_to_responses(artifacts)

    assert [response.preview for response in responses] == [{"title": "Membership Freeze Form"}] * 2
    assert [response.content for response in responses] == [artifact.content for artifact in artifacts]
    lookup.assert_awaited_once_with(db, artifact_type, include_unavailable=True, include_archived=True)


async def test_artifact_response_is_the_complete_store_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    artifact = ArtifactData(
        id="art-1",
        conversation_id="conv-1",
        artifact_type="response_test",
        content={"name": "Reviewed draft", "ratio": 1.0},
        state={"completed": True},
        created_by_part_id="part-created",
        updated_by_part_id="part-updated",
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(
        artifact_response,
        "compute_artifact_preview",
        lambda artifact_type, content: {
            "title": content["name"],
            "artifact_type": artifact_type,
        },
    )

    response = await artifact_response.artifact_to_response(artifact)

    assert response.model_dump() == {
        "id": "art-1",
        "conversation_id": "conv-1",
        "artifact_type": "response_test",
        "content": {"name": "Reviewed draft", "ratio": 1.0},
        "content_hash": "027dda189103f0944711b4a7d7c6c3c7acda1c7d0bcb56519d0cad3d015d3f38",
        "state": {"completed": True},
        "preview": {
            "title": "Reviewed draft",
            "artifact_type": "response_test",
        },
        "created_by_part_id": "part-created",
        "updated_by_part_id": "part-updated",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }

    # The server fingerprints its saved JSON bytes; browser JSON.stringify would turn 1.0 into 1.
    artifact.state = {"completed": False}
    artifact.content = {"ratio": 1.0, "name": "Reviewed draft"}
    state_only = await artifact_response.artifact_to_response(artifact)
    assert state_only.content_hash == response.content_hash
    artifact.content["ratio"] = 1
    revised = await artifact_response.artifact_to_response(artifact)
    assert revised.content_hash != response.content_hash
