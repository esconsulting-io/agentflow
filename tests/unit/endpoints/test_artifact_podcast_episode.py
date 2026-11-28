from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints import _artifact_podcast_episode as podcast_actions
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts.progress import ArtifactProgressContractError
from framework.database.base import ArtifactData
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _artifact(
    *,
    artifact_id: str = "art_podcast_1",
    artifact_type: str = "podcast_episode",
    content: dict | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id="conv_123",
        artifact_type=artifact_type,
        content=content
        or {
            "title": "Renewal Briefing",
            "description": "A quick recap.",
            "hosts": ["Maya", "Noah"],
            "script": [
                {"speaker": "A", "speaker_name": "Maya", "text": "Here is the setup.", "voice_id": "ara"},
                {"speaker": "B", "speaker_name": "Noah", "text": "Here is the move.", "voice_id": "rex"},
            ],
            "ai_disclosure": "AI-generated audio.",
            "audio_file_id": "file_old",
            "audio_filename": "Renewal-Briefing.mp3",
            "audio_content_type": "audio/mpeg",
            "duration_seconds": 12.0,
            "size_bytes": 2048,
            "script_model": "xai/grok-4.3",
            "tts_provider": "xai",
            "voice_a_id": "ara",
            "voice_b_id": "rex",
        },
        state={"stream_status": "complete"},
        created_by_part_id="call_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


async def _require_artifact(artifact: ArtifactData):
    async def _inner(artifact_id: str) -> ArtifactData:
        assert artifact_id == artifact.id
        return artifact

    return _inner


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_updates_transcript_voices(monkeypatch: pytest.MonkeyPatch):
    artifact = _artifact()
    state_updates: list[dict] = []
    content_updates: list[dict] = []
    content_state_updates: list[dict] = []

    async def _update_state(_artifact_id: str, state: dict):
        state_updates.append(state)
        return artifact

    async def _update_content_state(
        _artifact_id: str,
        content: dict,
        state: dict,
        updated_by_part_id: str,
        **_kwargs,
    ):
        content_updates.append(content)
        content_state_updates.append(state)
        return artifact.model_copy(
            update={
                "content": content,
                "state": {**artifact.state, **state},
                "updated_by_part_id": updated_by_part_id,
            }
        )

    synthesize_segments = AsyncMock(return_value=[b"segment-a", b"segment-b"])
    ingest_bytes = AsyncMock(
        return_value={
            "file_id": "file_new",
            "name": "Renewal-Briefing.mp3",
            "content_type": "audio/mpeg",
            "size": 4096,
        }
    )

    access_mock = AsyncMock()
    monkeypatch.setattr(podcast_actions, "require_conversation_access", access_mock)
    monkeypatch.setattr(podcast_actions.ArtifactService, "update_artifact_state", _update_state)
    monkeypatch.setattr(
        podcast_actions.ArtifactService,
        "update_artifact_content_state_with_context",
        _update_content_state,
    )
    execution_plan = object()
    monkeypatch.setattr(
        podcast_actions.podcast_audio,
        "resolve_xai_tts_execution_plan",
        AsyncMock(return_value=execution_plan),
    )
    monkeypatch.setattr(podcast_actions.podcast_audio, "synthesize_segments", synthesize_segments)
    monkeypatch.setattr(podcast_actions.podcast_audio, "stitch_mp3_segments", lambda _chunks: (b"mp3", 18.5))
    monkeypatch.setattr(podcast_actions.podcast_audio, "ingest_bytes", ingest_bytes)

    response = await podcast_actions.regenerate_podcast_episode_audio(
        artifact_id=artifact.id,
        body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId="eve", voiceBId="leo"),
        current_user=_test_user(),
        require_artifact=await _require_artifact(artifact),
    )

    assert response.success is True
    assert response.audio_file_id == "file_new"
    assert response.voice_a_id == "eve"
    assert response.voice_b_id == "leo"
    assert content_updates[-1]["audio_file_id"] == "file_new"
    assert content_updates[-1]["script"][0]["voice_id"] == "eve"
    assert content_updates[-1]["script"][1]["voice_id"] == "leo"
    assert state_updates[0]["stream_status"] == "executing"
    assert content_state_updates == [{"stream_status": "complete", "status_label": None, "progress_phase": None}]
    access_mock.assert_awaited_once_with(
        "conv_123", canonical_test_user_id("auth0|user_123"), required_access_level="editor"
    )
    synthesize_segments.assert_awaited_once()
    synthesized_content = synthesize_segments.await_args.args[0]
    assert synthesized_content["script"][0]["voice_id"] == "eve"
    assert synthesize_segments.await_args.kwargs["execution_plan"] is execution_plan
    assert synthesize_segments.await_args.kwargs["tenant_id"] == "tenant-a"
    assert synthesize_segments.await_args.kwargs["usage_context"].conversation_id == "conv_123"
    assert synthesize_segments.await_args.kwargs["usage_event_key_prefix"].startswith(
        "xai_tts:art_podcast_1:regeneration:"
    )
    ingest_bytes.assert_awaited_once()


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_rejects_wrong_artifact_type(monkeypatch: pytest.MonkeyPatch):
    artifact = _artifact(artifact_type="draft_email")
    monkeypatch.setattr(podcast_actions, "require_conversation_access", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact.id,
            body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId="eve"),
            current_user=_test_user(),
            require_artifact=await _require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    assert "not a podcast_episode artifact" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_rejects_unsupported_voice(monkeypatch: pytest.MonkeyPatch):
    artifact = _artifact()
    monkeypatch.setattr(podcast_actions, "require_conversation_access", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact.id,
            body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId="not-a-voice"),
            current_user=_test_user(),
            require_artifact=await _require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    assert "Unsupported xAI voice id" in str(exc_info.value.detail)


def test_regenerate_podcast_episode_audio_rejects_unknown_request_fields():
    with pytest.raises(ValidationError) as exc_info:
        podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId="eve", voiceCId="rex")

    assert "voiceCId" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_progress_maps_progress_contract_error(monkeypatch: pytest.MonkeyPatch):
    update_state = AsyncMock()

    def raise_progress_contract_error(*_args, **_kwargs):
        raise ArtifactProgressContractError("missing podcast progress metadata", tool_name="podcast_episode")

    monkeypatch.setattr(podcast_actions, "require_artifact_progress_state", raise_progress_contract_error)
    monkeypatch.setattr(podcast_actions.ArtifactService, "update_artifact_state", update_state)

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions._set_progress("art_podcast_1", index=1)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Podcast episode artifact progress configuration is invalid."
    update_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_rejects_whitespace_padded_voice(monkeypatch: pytest.MonkeyPatch):
    artifact = _artifact()
    synthesize_segments = AsyncMock()
    monkeypatch.setattr(podcast_actions, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(podcast_actions.podcast_audio, "synthesize_segments", synthesize_segments)

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact.id,
            body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId=" eve "),
            current_user=_test_user(),
            require_artifact=await _require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    assert "Unsupported xAI voice id" in str(exc_info.value.detail)
    synthesize_segments.assert_not_awaited()


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_rejects_whitespace_padded_language(monkeypatch: pytest.MonkeyPatch):
    artifact = _artifact()
    synthesize_segments = AsyncMock()
    monkeypatch.setattr(podcast_actions, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(podcast_actions.podcast_audio, "synthesize_segments", synthesize_segments)

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact.id,
            body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(language=" en "),
            current_user=_test_user(),
            require_artifact=await _require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    assert "language must be a valid BCP-47 language code" in str(exc_info.value.detail)
    synthesize_segments.assert_not_awaited()


@pytest.mark.asyncio
async def test_regenerate_podcast_episode_audio_rejects_non_exact_transcript_speaker(
    monkeypatch: pytest.MonkeyPatch,
):
    artifact = _artifact(
        content={
            "title": "Renewal Briefing",
            "script": [
                {"speaker": " a ", "speaker_name": "Maya", "text": "Here is the setup.", "voice_id": "ara"},
                {"speaker": "B", "speaker_name": "Noah", "text": "Here is the move.", "voice_id": "rex"},
            ],
            "voice_a_id": "ara",
            "voice_b_id": "rex",
        }
    )
    synthesize_segments = AsyncMock()
    monkeypatch.setattr(podcast_actions, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(podcast_actions.podcast_audio, "synthesize_segments", synthesize_segments)

    with pytest.raises(HTTPException) as exc_info:
        await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact.id,
            body=podcast_actions.RegeneratePodcastEpisodeAudioRequest(voiceAId="eve"),
            current_user=_test_user(),
            require_artifact=await _require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    assert "invalid segment" in str(exc_info.value.detail)
    synthesize_segments.assert_not_awaited()
