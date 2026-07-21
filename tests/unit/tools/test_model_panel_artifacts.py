from unittest.mock import AsyncMock, patch

import pytest

from framework.services.artifact_service import ArtifactService
from tools.internal._model_panel_artifacts import (
    complete_model_panel_artifact,
    mark_model_panel_state,
    update_model_panel_artifact,
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_update_model_panel_artifact_requires_persisted_content() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="updating content"),
    ):
        await update_model_panel_artifact("art_1", {"answer": "partial"}, "message_1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_complete_model_panel_artifact_requires_persisted_terminal_state() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=object())),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="marking it complete"),
    ):
        await complete_model_panel_artifact("art_1", {"answer": "done"}, "message_1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mark_model_panel_state_requires_persisted_state() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=object())),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="marking it error"),
    ):
        await mark_model_panel_state(
            "art_1",
            {"answer": "partial"},
            "message_1",
            stream_status="error",
        )
