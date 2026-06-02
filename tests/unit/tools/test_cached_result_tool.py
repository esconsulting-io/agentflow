from dataclasses import dataclass
from typing import Any

import pytest

from framework.exceptions import ToolError
from tools.internal.cached_result import MAX_CACHE_LOOKUP_ID_CHARS, get_cached_result


@dataclass
class _Artifact:
    id: str
    conversation_id: str
    content: Any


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


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_artifact_content(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content="not a content object",
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="invalid content"):
        await get_cached_result("art_123", conversation_id="conv_current")


@pytest.mark.asyncio
async def test_get_cached_result_rejects_oversized_id_before_lookup(monkeypatch):
    async def _get_artifact(_artifact_id: str):
        raise AssertionError("artifact lookup should not run for invalid IDs")

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="cache_id must be a non-empty ID"):
        await get_cached_result("a" * (MAX_CACHE_LOOKUP_ID_CHARS + 1), conversation_id="conv_current")


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_result_cache_id_before_lookup(monkeypatch):
    class _Cache:
        async def get(self, *_args, **_kwargs):
            raise AssertionError("cache lookup should not run for malformed cr_ IDs")

    monkeypatch.setattr("tools.internal.cached_result.get_result_cache", lambda: _Cache())

    with pytest.raises(ToolError, match="cr_<12 lowercase hex characters>"):
        await get_cached_result("cr_not-a-cache-id", conversation_id="conv_current")


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_artifact_id_before_lookup(monkeypatch):
    async def _get_artifact(_artifact_id: str):
        raise AssertionError("artifact lookup should not run for malformed art_ IDs")

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="art_<1-128 URL-safe characters>"):
        await get_cached_result("art_bad/../id", conversation_id="conv_current")
