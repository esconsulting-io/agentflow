from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import ArtifactData
from framework.services.artifact_service import (
    APPROVAL_ARTIFACT_TYPE,
    ArtifactPresentationContractError,
    ArtifactService,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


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
        "framework.services.artifact_service.get_database",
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


async def test_custom_descriptors_use_instance_title_or_saved_label_not_member_name():
    artifact_type = "custom_artifact_98705d6be83a40cb8ceafda448265210"
    titled = _artifact("art_titled", artifact_type)
    titled.content = {"name": "Alex Riviera", "title": "Alex Riviera Membership Freeze Form"}
    untitled = _artifact("art_untitled", artifact_type)
    untitled.content = {"name": "Alex Riviera"}
    db = AsyncMock()
    db.get_artifacts_by_ids.return_value = [titled, untitled]
    with (
        patch("framework.services.artifact_service.get_database", new=AsyncMock(return_value=db)),
        patch(
            "framework.services.artifact_service.get_artifact",
            new=AsyncMock(return_value=SimpleNamespace(label="Membership Freeze Form")),
        ),
    ):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", [titled.id, untitled.id])
    assert [descriptor["title"] for descriptor in result] == [
        "Alex Riviera Membership Freeze Form",
        "Membership Freeze Form",
    ]


async def test_omits_deleted_presented_artifact():
    db = AsyncMock()
    db.get_artifacts_by_ids = AsyncMock(return_value=[])

    with patch(
        "framework.services.artifact_service.get_database",
        new=AsyncMock(return_value=db),
    ):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", ["art_deleted"])

    assert result == []


async def test_rejects_internal_presented_artifact():
    db = AsyncMock()
    db.get_artifacts_by_ids = AsyncMock(return_value=[_artifact("art_internal", APPROVAL_ARTIFACT_TYPE)])

    with (
        patch(
            "framework.services.artifact_service.get_database",
            new=AsyncMock(return_value=db),
        ),
        pytest.raises(ArtifactPresentationContractError, match="cannot be presented"),
    ):
        await ArtifactService.presented_artifact_descriptors("conv_1", ["art_internal"])


async def test_empty_artifact_ids_skip_database_lookup():
    get_database = AsyncMock()
    with patch("framework.services.artifact_service.get_database", new=get_database):
        result = await ArtifactService.presented_artifact_descriptors("conv_1", [])

    assert result == []
    get_database.assert_not_awaited()
