"""Read-only catalog and audio previews for the built-in xAI podcast voices."""

from __future__ import annotations

from fastapi import Response
from pydantic import BaseModel

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints._artifact_podcast_episode import (
    _audio_failure_copy,
    _tool_api_error,
    _tool_error_status,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party import podcast_audio, xai_tts_service
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.local_ttl_cache import MISSING
from agentflow_core.utils.lru_cache import LruCache

logger = get_logger()

_preview_cache: LruCache[tuple[str, str], bytes] = LruCache(max_weight=64)


class PodcastVoice(BaseModel):
    """A single built-in xAI TTS voice in the catalog response."""

    id: str
    label: str
    description: str


class PodcastVoiceCatalogResponse(BaseModel):
    """The full set of built-in podcast voices the SPA can offer."""

    voices: list[PodcastVoice]


def _builtin_voice(voice_id: str) -> podcast_audio.XAITTSVoice:
    for voice in podcast_audio.XAI_TTS_VOICES:
        if voice.id == voice_id:
            return voice
    raise ApiError(
        400,
        ErrorCode.PODCAST_VOICE_UNSUPPORTED,
        f"Voice previews are available only for built-in voices: {', '.join(podcast_audio.XAI_TTS_VOICE_IDS)}.",
    )


def list_podcast_voices() -> PodcastVoiceCatalogResponse:
    """Return the static catalog of built-in xAI podcast voices."""
    return PodcastVoiceCatalogResponse(
        voices=[
            PodcastVoice(id=voice.id, label=voice.label, description=voice.description)
            for voice in podcast_audio.XAI_TTS_VOICES
        ]
    )


async def preview_podcast_voice(*, voice_id: str, current_user: AuthenticatedPrincipal) -> Response:
    """Synthesize and stream a short audio preview for a built-in podcast voice."""
    voice = _builtin_voice(voice_id)
    language = podcast_audio.DEFAULT_LANGUAGE
    cache_key = (voice.id, language)

    cached = _preview_cache.get(cache_key)
    if cached is not MISSING:
        return Response(content=cached, media_type=podcast_audio.MP3_CONTENT_TYPE)

    try:
        execution_plan = await xai_tts_service.resolve_xai_tts_execution_plan(current_user.tenant_name)
        async with create_http_client(timeout=podcast_audio.TTS_HTTP_TIMEOUT) as client:
            audio = await xai_tts_service.synthesize_xai_tts_segment(
                client,
                api_key=execution_plan.api_key,
                text=f"Hi, I'm {voice.label}. This is how I'll sound on your podcast.",
                voice_id=voice.id,
                language=language,
                execution_plan=execution_plan,
            )
    except ToolError as exc:
        logger.warning(
            f"Podcast voice preview failed voice_id={voice.id}",
            event="podcast_voice_preview.failed",
            data={"voice_id": voice.id, "error": redact_text(str(exc))},
        )
        detail = _audio_failure_copy(
            _tool_error_status(exc),
            invalid="This voice cannot be previewed. Choose one of the built-in voices.",
            failed="The voice preview could not be generated. Try again shortly.",
        )
        raise _tool_api_error(exc, detail) from exc

    _preview_cache.set(cache_key, audio)
    return Response(content=audio, media_type=podcast_audio.MP3_CONTENT_TYPE)


__all__ = [
    "PodcastVoice",
    "PodcastVoiceCatalogResponse",
    "list_podcast_voices",
    "preview_podcast_voice",
]
