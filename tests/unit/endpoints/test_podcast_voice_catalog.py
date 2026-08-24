from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, Response
import pytest

from app.endpoints import _podcast_voice_catalog as voice_catalog
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.services import xai_tts_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tools.internal import podcast_episode as podcast_tool

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


@pytest.fixture(autouse=True)
def _clear_preview_cache():
    voice_catalog._preview_cache.clear()
    yield
    voice_catalog._preview_cache.clear()


def test_list_podcast_voices_returns_all_builtins():
    response = voice_catalog.list_podcast_voices()

    voices = {voice.id: voice for voice in response.voices}
    assert set(voices) == {"eve", "ara", "rex", "sal", "leo"}
    assert voices["ara"].label == "Ara"
    assert voices["ara"].description == "warm and friendly"
    assert voices["leo"].label == "Leo"
    assert voices["leo"].description == "authoritative and strong"


def test_voice_catalog_matches_tool_source_of_truth():
    response = voice_catalog.list_podcast_voices()

    assert [voice.id for voice in response.voices] == list(podcast_tool._XAI_TTS_VOICE_IDS)
    for voice in response.voices:
        assert podcast_tool._XAI_TTS_VOICE_LABELS[voice.id] == f"{voice.label} - {voice.description}"


@pytest.mark.asyncio
async def test_preview_rejects_unknown_voice(monkeypatch: pytest.MonkeyPatch):
    synthesize = AsyncMock()
    monkeypatch.setattr(xai_tts_service, "synthesize_xai_tts_segment", synthesize)

    with pytest.raises(HTTPException) as exc_info:
        await voice_catalog.preview_podcast_voice(voice_id="abcd1234", current_user=_test_user())

    assert exc_info.value.status_code == 400
    assert "built-in voices" in str(exc_info.value.detail)
    synthesize.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_returns_audio_and_caches(monkeypatch: pytest.MonkeyPatch):
    synthesize = AsyncMock(return_value=b"preview-mp3")
    execution_plan = SimpleNamespace(api_key="xai-key")
    monkeypatch.setattr(
        xai_tts_service,
        "resolve_xai_tts_execution_plan",
        AsyncMock(return_value=execution_plan),
    )
    monkeypatch.setattr(xai_tts_service, "synthesize_xai_tts_segment", synthesize)

    first = await voice_catalog.preview_podcast_voice(voice_id="ara", current_user=_test_user())
    assert isinstance(first, Response)
    assert first.media_type == podcast_tool._MP3_CONTENT_TYPE
    assert first.body == b"preview-mp3"

    second = await voice_catalog.preview_podcast_voice(voice_id="ara", current_user=_test_user())
    assert second.body == b"preview-mp3"

    synthesize.assert_awaited_once()
    assert synthesize.await_args.kwargs["voice_id"] == "ara"
    assert synthesize.await_args.kwargs["text"] == "Hi, I'm Ara. This is how I'll sound on your podcast."
    assert synthesize.await_args.kwargs["language"] == podcast_tool._DEFAULT_LANGUAGE
    assert synthesize.await_args.kwargs["execution_plan"] is execution_plan


@pytest.mark.asyncio
async def test_preview_maps_xai_tool_error_to_status(monkeypatch: pytest.MonkeyPatch):
    from framework.exceptions import ToolError

    monkeypatch.setattr(
        xai_tts_service,
        "resolve_xai_tts_execution_plan",
        AsyncMock(return_value=SimpleNamespace(api_key="xai-key")),
    )
    monkeypatch.setattr(
        xai_tts_service,
        "synthesize_xai_tts_segment",
        AsyncMock(side_effect=ToolError("xAI TTS request failed with status 500.", tool_name="create_podcast_episode")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await voice_catalog.preview_podcast_voice(voice_id="eve", current_user=_test_user())

    assert exc_info.value.status_code == 502
    assert "xAI TTS request failed" in str(exc_info.value.detail)
    assert ("eve", podcast_tool._DEFAULT_LANGUAGE) not in voice_catalog._preview_cache
