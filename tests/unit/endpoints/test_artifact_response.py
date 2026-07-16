from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.endpoints import _artifact_response as artifact_response
from framework.database.base import ArtifactData

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_artifact_response_is_the_complete_store_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    artifact = ArtifactData(
        id="art-1",
        conversation_id="conv-1",
        artifact_type="response_test",
        content={"name": "Reviewed draft"},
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

    response = artifact_response.artifact_to_response(artifact)

    assert response.model_dump() == {
        "id": "art-1",
        "conversation_id": "conv-1",
        "artifact_type": "response_test",
        "content": {"name": "Reviewed draft"},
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
