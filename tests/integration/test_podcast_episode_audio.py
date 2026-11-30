"""An authored ``podcast_episode`` is saved from the model's script and the server records its audio afterwards.

Real PostgreSQL, the authored-content seam the inline tag and ``create_artifact`` share, ``ArtifactService`` and the
background ``after_create`` step. Only the paid xAI request, the FFmpeg stitch and object storage are substituted.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.artifacts import podcast_audio
from framework.artifacts.authored_content import AuthoredArtifactContent
from framework.artifacts.generation_errors import AuthoredArtifactValidationError
from framework.database.connection import tenant_context
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.streaming.artifact_parsers import parse_artifact_xml
from tests.integration import test_html_canvas_persistence as canvas_persistence
from tests.integration.test_html_canvas_persistence import _artifacts, _canvas_writer

tenant = canvas_persistence.tenant
conversation = canvas_persistence.conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_TAG = (
    '<podcast_episode>{"title": "Renewal Briefing", "description": "Where the Acme renewal stands.", '
    '"hosts": ["Maya", "Noah"], "voice_a_id": "leo", "voice_b_id": "rex", "language": "en-US", '
    '"script": [{"speaker": "A", "text": "Acme renews in March."}, '
    '{"speaker": "B", "text": "And the champion just changed."}]}</podcast_episode>'
)


@pytest.fixture
def tts(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The paid xAI request, the FFmpeg stitch and S3 storage; every other step runs for real."""
    recorded = SimpleNamespace(segments=[], failure=None)

    async def synthesize(_client: Any, *, text: str, voice_id: str, language: str, **_kwargs: Any) -> bytes:
        if recorded.failure is not None:
            raise recorded.failure
        recorded.segments.append((text, voice_id, language))
        return b"segment"

    storage = SimpleNamespace(upload_file=AsyncMock(return_value="attachments/podcast"), delete_file=AsyncMock())
    monkeypatch.setattr("framework.attachments.ingestion.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(
        podcast_audio, "resolve_xai_tts_execution_plan", AsyncMock(return_value=SimpleNamespace(api_key="xai-test-key"))
    )
    monkeypatch.setattr(podcast_audio, "synthesize_xai_tts_segment", synthesize)
    monkeypatch.setattr(podcast_audio, "stitch_mp3_segments", lambda chunks: (b"mp3" * len(chunks), 125.0))
    return recorded


async def _author(conversation: tuple[str, str], tag: str, *, previous: dict[str, Any] | None = None) -> Any:
    conversation_id, message_id = conversation
    content = await AuthoredArtifactContent(conversation_id).prepare(
        "podcast_episode", parse_artifact_xml("podcast_episode", tag), previous=previous
    )
    return await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type="podcast_episode",
        content=content,
        created_by_part_id=message_id,
        state={"stream_status": "complete", "status_label": None, "progress_phase": None},
    )


async def test_authored_episode_is_saved_executing_then_recorded_in_the_background(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    async with _canvas_writer(tenant, conversation):
        created = await _author(conversation, _TAG)
        assert created.state["stream_status"] == "executing"
        assert created.content["audio_file_id"] is None
        assert [(turn["speaker_name"], turn["voice_id"]) for turn in created.content["script"]] == [
            ("Maya", "leo"),
            ("Noah", "rex"),
        ]

    [episode] = await _artifacts(tenant, conversation[0])
    assert tts.segments == [
        ("Acme renews in March.", "leo", "en-US"),
        ("And the champion just changed.", "rex", "en-US"),
    ]
    assert episode.state["stream_status"] == "complete"
    assert episode.state["status_label"] is None
    assert episode.content["audio_file_id"]
    assert episode.content["audio_filename"] == "Renewal-Briefing.mp3"
    assert episode.content["duration_seconds"] == 125.0
    assert episode.content["script"] == created.content["script"]


async def test_failed_recording_is_stored_on_the_episode_for_the_card(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    tts.failure = ToolError("xAI TTS request failed with status 503.", tool_name="podcast_episode")
    async with _canvas_writer(tenant, conversation):
        await _author(conversation, _TAG)

    [episode] = await _artifacts(tenant, conversation[0])
    assert episode.state["stream_status"] == "error"
    assert episode.state["status_label"] == "xAI TTS request failed with status 503."
    assert episode.content["audio_file_id"] is None


async def test_recording_without_a_creating_part_fails_before_paid_audio(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    async with _canvas_writer(tenant, conversation):
        content = await AuthoredArtifactContent(conversation[0]).prepare(
            "podcast_episode", parse_artifact_xml("podcast_episode", _TAG)
        )
        created = await ArtifactService.create_artifact(
            conversation_id=conversation[0],
            artifact_type="podcast_episode",
            content=content,
            created_by_part_id=conversation[1],
            state={"stream_status": "executing"},
        )
        await podcast_audio.record_authored_episode_audio(created.model_copy(update={"created_by_part_id": None}))

    assert tts.segments == []
    [episode] = await _artifacts(tenant, conversation[0])
    assert episode.state["stream_status"] == "error"
    assert episode.state["status_label"] == "Podcast audio could not be generated."
    assert episode.content["audio_file_id"] is None


async def test_authored_episode_cannot_supply_server_managed_audio(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    forged = _TAG.replace('"title": "Renewal Briefing"', '"title": "Renewal Briefing", "audio_file_id": "file_other"')
    async with _canvas_writer(tenant, conversation):
        with pytest.raises(AuthoredArtifactValidationError, match="audio_file_id are set by the server"):
            await _author(conversation, forged)

    assert await _artifacts(tenant, conversation[0]) == []
    assert tts.segments == []


async def test_recorded_script_cannot_be_revised_but_its_text_fields_can(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    async with _canvas_writer(tenant, conversation):
        created = await _author(conversation, _TAG)
    async with tenant_context(tenant):
        author = AuthoredArtifactContent(conversation[0])
        rewritten = {**created.content, "script": [dict(turn, text="New words.") for turn in created.content["script"]]}
        with pytest.raises(AuthoredArtifactValidationError, match="script cannot be revised"):
            await author.prepare("podcast_episode", rewritten, previous=created.content)
        retitled = await author.prepare(
            "podcast_episode", {**created.content, "title": "Acme"}, previous=created.content
        )
    assert retitled["title"] == "Acme"


def _old_tool_episode(*, script: list[dict[str, Any]], hosts: list[str]) -> dict[str, Any]:
    """Content exactly as ``create_podcast_episode`` stored it: no ``language``, a ``script_model``, nullable text."""
    return {
        "title": "Renewal Briefing",
        "description": None,
        "source_summary": None,
        "hosts": hosts,
        "script": script,
        "ai_disclosure": "AI-generated audio.",
        "audio_file_id": "file_old",
        "audio_filename": "Renewal-Briefing.mp3",
        "audio_content_type": "audio/mpeg",
        "duration_seconds": 12.0,
        "size_bytes": 10,
        "script_model": "xai/grok-4.3",
        "tts_provider": "xai",
        "voice_a_id": "ara",
        "voice_b_id": "rex",
    }


async def _regenerate(tenant: str, artifact_id: str, body: Any) -> Any:
    from app.endpoints import _artifact_podcast_episode as podcast_actions
    from app.endpoints.artifacts import _require_artifact
    from tests.fixtures.principals import authenticated_principal_fixture

    async with tenant_context(tenant):
        return await podcast_actions.regenerate_podcast_episode_audio(
            artifact_id=artifact_id,
            body=body,
            current_user=authenticated_principal_fixture(user_id=canvas_persistence._OWNER, tenant_name=tenant),
            require_artifact=_require_artifact,
        )


async def test_regenerating_an_episode_the_retired_tool_wrote_records_new_audio(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    from app.endpoints._artifact_podcast_episode import RegeneratePodcastEpisodeAudioRequest

    conversation_id, message_id = conversation
    stored = _old_tool_episode(
        hosts=["Maya", "Noah"],
        script=[
            {"speaker": "A", "speaker_name": "Maya", "text": "Hello.", "voice_id": "ara"},
            {"speaker": "B", "speaker_name": "Noah", "text": "Hi.", "voice_id": "rex"},
        ],
    )
    async with _canvas_writer(tenant, conversation):
        old = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="podcast_episode",
            content=stored,
            created_by_part_id=message_id,
            state={"stream_status": "complete"},
            validate_content=False,
        )

    response = await _regenerate(tenant, old.id, RegeneratePodcastEpisodeAudioRequest(voiceAId="eve"))

    [episode] = await _artifacts(tenant, conversation_id)
    assert response.success is True
    assert tts.segments == [("Hello.", "eve", "en"), ("Hi.", "rex", "en")]
    assert episode.state["stream_status"] == "complete"
    assert episode.content["audio_file_id"] == response.audio_file_id != "file_old"
    assert (episode.content["language"], episode.content["voice_a_id"]) == ("en", "eve")
    assert episode.content["script_model"] == "xai/grok-4.3"
    assert [turn["voice_id"] for turn in episode.content["script"]] == ["eve", "rex"]


async def test_regenerating_a_failed_retired_tool_episode_without_a_transcript_is_refused_untouched(
    tenant: str, conversation: tuple[str, str], tts: SimpleNamespace
) -> None:
    from fastapi import HTTPException

    from app.endpoints._artifact_podcast_episode import RegeneratePodcastEpisodeAudioRequest

    conversation_id, message_id = conversation
    async with _canvas_writer(tenant, conversation):
        failed = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="podcast_episode",
            content=_old_tool_episode(hosts=[], script=[]),
            created_by_part_id=message_id,
            state={"stream_status": "error", "status_label": "Podcast generation failed"},
            validate_content=False,
        )

    with pytest.raises(HTTPException) as refused:
        await _regenerate(tenant, failed.id, RegeneratePodcastEpisodeAudioRequest())

    [episode] = await _artifacts(tenant, conversation_id)
    assert (refused.value.status_code, refused.value.detail) == (
        400,
        "Podcast transcript is required before audio can be regenerated.",
    )
    assert tts.segments == []
    assert episode.state == failed.state
