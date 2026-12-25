from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.endpoints import chat_replay

pytestmark = [pytest.mark.asyncio]

_CONV_ID = "conv_payload"


def _marker(artifact_id: str) -> str:
    return (
        f'<artifact-marker type="draft_email" id="{artifact_id}" '
        'stream_status="complete" has_renderable_payload="true" />'
    )


async def test_no_assistant_message_short_circuits(monkeypatch):
    presented = AsyncMock()
    monkeypatch.setattr(chat_replay.ArtifactService, "presented_artifact_descriptors", presented)

    assert await chat_replay._presented_artifacts_payload(_CONV_ID, None) == {}
    presented.assert_not_awaited()


async def test_returns_only_artifacts_presented_by_the_root_agent(monkeypatch):
    descriptors = [{"artifact_id": "art_draft", "artifact_type": "draft_email", "title": "Draft"}]
    presented = AsyncMock(return_value=descriptors)
    monkeypatch.setattr(chat_replay.ArtifactService, "presented_artifact_descriptors", presented)

    result = await chat_replay._presented_artifacts_payload(_CONV_ID, _marker("art_draft"))

    assert result == {"artifacts": descriptors}
    presented.assert_awaited_once_with(_CONV_ID, ["art_draft"])


async def test_no_presented_artifacts_omits_the_key(monkeypatch):
    presented = AsyncMock(return_value=[])
    monkeypatch.setattr(chat_replay.ArtifactService, "presented_artifact_descriptors", presented)

    assert await chat_replay._presented_artifacts_payload(_CONV_ID, "Done") == {}
    presented.assert_awaited_once_with(_CONV_ID, [])


async def test_service_failure_surfaces(monkeypatch):
    monkeypatch.setattr(
        chat_replay.ArtifactService,
        "presented_artifact_descriptors",
        AsyncMock(side_effect=RuntimeError("artifact store unavailable")),
    )

    with pytest.raises(RuntimeError, match="artifact store unavailable"):
        await chat_replay._presented_artifacts_payload(_CONV_ID, _marker("art_1"))
