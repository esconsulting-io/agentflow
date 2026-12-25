from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.artifacts.writer import ArtifactPresentationContractError
from agentflow_core.database.base import ArtifactData

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def use_artifact_read_double(monkeypatch):
    monkeypatch.setattr("agentflow_core.artifacts.writer.ArtifactReadStore", lambda db: db)


def _artifact(artifact_id: str, artifact_type: str) -> ArtifactData:
    return ArtifactData(
        id=artifact_id,
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content={"title": artifact_id},
    )


async def test_describes_exact_conversation_artifacts_in_marker_order():
    artifacts = {
        "art_second": _artifact("art_second", "draft_plan"),
        "art_first": _artifact("art_first", "draft_email"),
    }
    db = AsyncMock()
    db.get_artifacts_by_ids = AsyncMock(return_value=list(artifacts.values()))

    with patch(
        "agentflow_core.artifacts.writer.get_database",
        new=AsyncMock(return_value=db),
    ):
        result = await ArtifactService.presented_artifact_descriptors(
            "conv_1",
            ["art_second", "art_first"],
        )

    assert result == [
        {"artifact_id": "art_second", "artifact_type": "draft_plan", "title": "art_second"},
        {"artifact_id": "art_first", "artifact_type": "draft_email", "title": "art_first"},
    ]
    db.get_artifacts_by_ids.assert_awaited_once_with("conv_1", ["art_second", "art_first"])


async def test_custom_descriptors_bulk_labels_only_for_untitled_types_preserving_order():
    type_count = 2
    rows = []
    labels = {}
    for index in range(type_count):
        artifact_type = f"custom_artifact_{index:032x}"
        labels[artifact_type] = f"Saved type {index}"
        titled = _artifact(f"art_titled_{index}", artifact_type)
        titled.content = {"name": "Alex Riviera", "title": f"Specific instance {index}"}
        untitled = _artifact(f"art_untitled_{index}", artifact_type)
        untitled.content = {"name": "Alex Riviera"}
        rows.extend([titled, untitled])
    db = AsyncMock()
    db.get_artifacts_by_ids.return_value = rows
    batch = AsyncMock(return_value=labels)
    with (
        patch("agentflow_core.artifacts.writer.get_database", new=AsyncMock(return_value=db)),
        patch("agentflow_core.artifacts.writer.get_artifact_labels", new=batch),
    ):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", [row.id for row in rows])
        assert [descriptor["title"] for descriptor in result] == [
            title for index in range(type_count) for title in (f"Specific instance {index}", f"Saved type {index}")
        ]
        batch.assert_awaited_once_with(db, sorted(labels))
        batch.reset_mock()
        db.get_artifacts_by_ids.return_value = rows[::2]
        await ArtifactService.presented_artifact_descriptors("conv_1", [row.id for row in rows[::2]])
        batch.assert_not_awaited()


async def test_omits_deleted_presented_artifact():
    db = AsyncMock()
    db.get_artifacts_by_ids = AsyncMock(return_value=[])

    with patch(
        "agentflow_core.artifacts.writer.get_database",
        new=AsyncMock(return_value=db),
    ):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", ["art_deleted"])

    assert result == []


async def test_rejects_internal_presented_artifact():
    db = AsyncMock()
    db.get_artifacts_by_ids = AsyncMock(return_value=[_artifact("art_internal", APPROVAL_ARTIFACT_TYPE)])

    with (
        patch(
            "agentflow_core.artifacts.writer.get_database",
            new=AsyncMock(return_value=db),
        ),
        pytest.raises(ArtifactPresentationContractError, match="cannot be presented"),
    ):
        await ArtifactService.presented_artifact_descriptors("conv_1", ["art_internal"])


async def test_empty_artifact_ids_skip_database_lookup():
    get_database = AsyncMock()
    with patch("agentflow_core.artifacts.writer.get_database", new=get_database):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", [])

    assert result == []
    get_database.assert_not_awaited()
