from dataclasses import dataclass
from typing import Any

import pytest

from framework.exceptions import ToolError
from tools.internal.cached_result import get_cached_result


@dataclass
class _Artifact:
    id: str
    conversation_id: str
    content: dict[str, Any]


@pytest.mark.asyncio
async def test_get_cached_result_returns_artifact_content_for_current_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content={"summary": "full artifact"},
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    result = await get_cached_result("art_123", conversation_id="conv_current")

    assert result == {"summary": "full artifact"}


@pytest.mark.asyncio
async def test_get_cached_result_rejects_artifact_from_another_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_other",
            content={"summary": "private artifact"},
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="not found in this conversation"):
        await get_cached_result("art_123", conversation_id="conv_current")
