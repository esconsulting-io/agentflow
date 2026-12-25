"""Podcast episode artifact action helpers."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.artifact_action_helpers import RequireArtifact
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from agentflow_core.artifacts.progress import ArtifactProgressContractError, require_artifact_progress_state
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.base import ArtifactData
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party import podcast_audio
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.security.redaction import redact_text

logger = get_logger()

_ARTIFACT_TYPE = "podcast_episode"
_PROGRESS_CONTRACT_ERROR_DETAIL = "Podcast episode artifact progress configuration is invalid."


class RegeneratePodcastEpisodeAudioRequest(BaseModel):
    """Request body for re-synthesizing a podcast episode's audio."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    voice_a_id: str | None = Field(default=None, max_length=64)
    voice_b_id: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=24)


class RegeneratePodcastEpisodeAudioResponse(BaseModel):
    """Response for podcast audio regeneration."""

    success: bool
    message: str | None = None
    error: str | None = None
    artifact_id: str
    audio_file_id: str | None = None
    audio_filename: str | None = None
    duration_seconds: float | None = None
    size_bytes: int | None = None
    voice_a_id: str
    voice_b_id: str


def _require_podcast_episode_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != _ARTIFACT_TYPE:
        raise ApiError(
            400, ErrorCode.ARTIFACT_TYPE_MISMATCH, f"Artifact {artifact_id} is not a podcast_episode artifact"
        )


def _resolve_language(value: str | None) -> str:
    if value is None:
        return podcast_audio.DEFAULT_LANGUAGE
    try:
        return podcast_audio.language_code(value)
    except ToolError as exc:
        raise ApiError(400, ErrorCode.PODCAST_LANGUAGE_INVALID, _tool_error_message(exc)) from exc


def _tool_error_message(exc: ToolError) -> str:
    raw = getattr(exc, "message", None) or str(exc)
    return redact_text(raw, max_chars=200)


def _tool_error_status(exc: ToolError) -> int:
    message = _tool_error_message(exc).lower()
    if (
        "unsupported" in message
        or "too many" in message
        or "too long" in message
        or "requires" in message
        or "must be" in message
    ):
        return 400
    if "xai" in message:
        return 502
    return 500


def _tool_api_error(exc: ToolError, message: str) -> ApiError:
    status_code = _tool_error_status(exc)
    return ApiError(status_code, ErrorCode.PODCAST_TOOL_FAILED, message)


def _audio_failure_copy(status_code: int, *, invalid: str, failed: str) -> str:
    """Authored client copy for a podcast ToolError by its status; the tool's own text stays in the logs."""
    if status_code == 400:
        return invalid
    if status_code == 502:
        return "The text-to-speech provider could not synthesize the audio. Try again shortly."
    return failed


def _content_with_updated_voices(
    content: dict[str, Any],
    *,
    voice_a_id: str,
    voice_b_id: str,
    language: str,
) -> dict[str, Any]:
    updated = deepcopy(content)
    script = updated.get("script")
    if not isinstance(script, list) or not script:
        raise ApiError(
            400,
            ErrorCode.PODCAST_TRANSCRIPT_REQUIRED,
            "Podcast transcript is required before audio can be regenerated.",
        )

    voice_by_speaker = {"A": voice_a_id, "B": voice_b_id}
    updated_script: list[dict[str, Any]] = []
    for raw_segment in script:
        if not isinstance(raw_segment, dict):
            raise ApiError(400, ErrorCode.PODCAST_SEGMENT_INVALID, "Podcast transcript contains an invalid segment.")
        speaker = raw_segment.get("speaker")
        text = raw_segment.get("text")
        if speaker not in voice_by_speaker or not isinstance(text, str) or not text.strip():
            raise ApiError(400, ErrorCode.PODCAST_SEGMENT_INVALID, "Podcast transcript contains an invalid segment.")
        segment = dict(raw_segment)
        segment["voice_id"] = voice_by_speaker[speaker]
        updated_script.append(segment)

    updated["script"] = updated_script
    updated["tts_provider"] = "xai"
    updated["voice_a_id"] = voice_a_id
    updated["voice_b_id"] = voice_b_id
    updated["language"] = language
    updated.setdefault("audio_content_type", podcast_audio.MP3_CONTENT_TYPE)
    return updated


async def _set_progress(artifact_id: str, *, index: int) -> None:
    try:
        progress_state = require_artifact_progress_state(_ARTIFACT_TYPE, index=index)
    except ArtifactProgressContractError as exc:
        logger.error(
            "Podcast artifact progress configuration is invalid",
            event="podcast.progress_contract_error",
            data={"error": str(exc)},
        )
        raise ApiError(500, ErrorCode.PODCAST_PROGRESS_INVALID, _PROGRESS_CONTRACT_ERROR_DETAIL) from exc
    await ArtifactService.update_artifact_state(
        artifact_id,
        {
            "stream_status": "executing",
            **progress_state,
        },
    )


async def regenerate_podcast_episode_audio(
    *,
    artifact_id: str,
    body: RegeneratePodcastEpisodeAudioRequest,
    current_user: AuthenticatedPrincipal,
    require_artifact: RequireArtifact,
) -> RegeneratePodcastEpisodeAudioResponse:
    """Re-synthesize an existing podcast episode artifact with selected voices."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_podcast_episode_artifact(artifact, artifact_id)

    if not isinstance(artifact.content, dict):
        raise ApiError(400, ErrorCode.PODCAST_CONTENT_INVALID, "Podcast artifact content is invalid.")

    try:
        voice_a_id = podcast_audio.voice_id(
            body.voice_a_id or artifact.content.get("voice_a_id"),
            podcast_audio.DEFAULT_VOICE_A,
        )
        voice_b_id = podcast_audio.voice_id(
            body.voice_b_id or artifact.content.get("voice_b_id"),
            podcast_audio.DEFAULT_VOICE_B,
        )
    except ToolError as exc:
        logger.warning("Podcast voice resolution failed", event="podcast_regeneration.voice_failed", exc_info=True)
        detail = _audio_failure_copy(
            _tool_error_status(exc),
            invalid="The selected podcast voice is not supported. Choose one of the built-in voices.",
            failed="The selected podcast voices could not be resolved. Try again shortly.",
        )
        raise _tool_api_error(exc, detail) from exc
    # Episodes saved before the content recorded a language were spoken in the default language.
    language = _resolve_language(body.language if body.language is not None else artifact.content.get("language"))
    content = _content_with_updated_voices(
        artifact.content,
        voice_a_id=voice_a_id,
        voice_b_id=voice_b_id,
        language=language,
    )

    try:
        dispatch_id = uuid.uuid4().hex
        audio = await podcast_audio.record_episode_audio(
            content,
            conversation_id=artifact.conversation_id,
            language=language,
            tenant_id=current_user.tenant_name,
            agent_id="universal",
            uploaded_by_user_id=current_user.user_id,
            usage_context=LLMUsageContext(
                agent_name=SYSTEM_USAGE_AGENT_NAME,
                conversation_id=artifact.conversation_id,
                call_id=f"podcast_regeneration:{dispatch_id}",
            ),
            usage_event_key_prefix=f"xai_tts:{artifact_id}:regeneration:{dispatch_id}",
            advance=lambda index: _set_progress(artifact_id, index=index),
        )
        content.update(audio)
        updated = await ArtifactService.update_artifact_content_state_with_context(
            artifact_id,
            content,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
            updated_by_part_id=current_user.user_id,
            server_managed_write=True,
        )
        if updated is None:
            raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

        return RegeneratePodcastEpisodeAudioResponse(
            success=True,
            message="Podcast audio regenerated successfully",
            artifact_id=artifact_id,
            audio_file_id=str(audio["audio_file_id"]),
            audio_filename=str(audio["audio_filename"]),
            duration_seconds=float(audio["duration_seconds"]),
            size_bytes=int(audio["size_bytes"]),
            voice_a_id=voice_a_id,
            voice_b_id=voice_b_id,
        )
    except HTTPException:
        raise
    except ToolError as exc:
        logger.warning("Podcast audio regeneration failed", event="podcast_regeneration.audio_failed", exc_info=True)
        status_code = _tool_error_status(exc)
        detail = _audio_failure_copy(
            status_code,
            invalid="The podcast episode's script is invalid, so its audio could not be regenerated.",
            failed="Podcast audio could not be regenerated. Try again shortly.",
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": detail[: podcast_audio.STATUS_LABEL_MAX_CHARS]},
        )
        raise _tool_api_error(exc, detail) from exc
    except Exception:
        logger.error(
            f"Failed to regenerate podcast episode audio artifact_id={artifact_id} user_id={current_user.user_id}",
            event="podcast_episode.audio_regenerate.failed",
            exc_info=True,
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": "Failed to regenerate podcast audio."},
        )
        raise ApiError(500, ErrorCode.PODCAST_REGENERATION_FAILED, "Failed to regenerate podcast audio") from None


__all__ = [
    "RegeneratePodcastEpisodeAudioRequest",
    "RegeneratePodcastEpisodeAudioResponse",
    "regenerate_podcast_episode_audio",
]
