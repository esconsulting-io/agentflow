from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import ArtifactData
from framework.services.artifact_service import (
    INTERNAL_ARTIFACT_TYPES,
    ArtifactService,
    artifact_creator_part_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_run_scope"
_ROOT_CALL_ID = "call_root"
_SUB_CALL_ID = "call_sub"


def _artifact(*, artifact_id: str, artifact_type: str, content: dict) -> ArtifactData:
    return ArtifactData(
        id=artifact_id,
        conversation_id=_CONV_ID,
        artifact_type=artifact_type,
        content=content,
    )


def _patch_creator_query(artifacts: list[ArtifactData]):
    """Stub the SQL boundary; the run-matched, non-internal rows it would return."""
    db = AsyncMock()
    db.get_artifacts_by_creator_part_ids = AsyncMock(return_value=artifacts)
    return db, patch(
        "framework.services.artifact_service.get_database",
        new=AsyncMock(return_value=db),
    )


async def test_shapes_descriptors_and_passes_run_part_ids_and_internal_exclusion_to_sql():
    db, patched = _patch_creator_query(
        [
            _artifact(artifact_id="art_draft", artifact_type="draft_email", content={"subject": "Draft from step 1"}),
            _artifact(artifact_id="art_plan", artifact_type="draft_plan", content={"title": "Sub-agent plan"}),
        ]
    )
    with patched:
        produced = await ArtifactService.produced_artifacts_for_run(_CONV_ID, [_ROOT_CALL_ID, _SUB_CALL_ID])

    assert produced == [
        {"artifact_id": "art_draft", "artifact_type": "draft_email", "title": "Draft from step 1"},
        {"artifact_id": "art_plan", "artifact_type": "draft_plan", "title": "Sub-agent plan"},
    ]
    # The run's call_ids are mapped to their stamped creator part-ids, and internal
    # types are excluded in SQL, not in Python.
    db.get_artifacts_by_creator_part_ids.assert_awaited_once_with(
        _CONV_ID,
        sorted({artifact_creator_part_id(_ROOT_CALL_ID), artifact_creator_part_id(_SUB_CALL_ID)}),
        exclude_artifact_types=tuple(INTERNAL_ARTIFACT_TYPES),
    )


async def test_omits_title_when_content_has_no_title_field():
    _db, patched = _patch_creator_query(
        [_artifact(artifact_id="art_no_title", artifact_type="draft_email", content={"body": "no titley keys"})]
    )
    with patched:
        produced = await ArtifactService.produced_artifacts_for_run(_CONV_ID, [_ROOT_CALL_ID])

    assert produced == [{"artifact_id": "art_no_title", "artifact_type": "draft_email"}]


async def test_empty_call_set_short_circuits_without_db_call():
    db, patched = _patch_creator_query([])
    with patched:
        produced = await ArtifactService.produced_artifacts_for_run(_CONV_ID, [])

    assert produced == []
    db.get_artifacts_by_creator_part_ids.assert_not_awaited()


async def test_blank_call_ids_are_dropped_before_mapping():
    db, patched = _patch_creator_query([])
    with patched:
        produced = await ArtifactService.produced_artifacts_for_run(_CONV_ID, ["", _ROOT_CALL_ID])

    assert produced == []
    db.get_artifacts_by_creator_part_ids.assert_awaited_once_with(
        _CONV_ID,
        [artifact_creator_part_id(_ROOT_CALL_ID)],
        exclude_artifact_types=tuple(INTERNAL_ARTIFACT_TYPES),
    )
