"""Podcast episode artifact action helpers."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any
import uuid

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import RequireArtifact
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts.progress import ArtifactProgressContractError, require_artifact_progress_state
from framework.attachments import ingest_bytes
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.security.redaction import redact_text
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from tools.internal import podcast_episode as podcast_tool

logger = get_logger()

_ARTIFACT_TYPE = "podcast_episode"
_ACTION_SOURCE = "podcast_audio"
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
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a podcast_episode artifact",
        )


def _resolve_language(value: str | None) -> str:
    if value is None:
        return podcast_tool._DEFAULT_LANGUAGE
    try:
        return podcast_tool._language_code(value)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=_tool_error_message(exc)) from exc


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


def _content_with_updated_voices(
    content: dict[str, Any],
    *,
    voice_a_id: str,
    voice_b_id: str,
) -> dict[str, Any]:
    updated = deepcopy(content)
    script = updated.get("script")
    if not isinstance(script, list) or not script:
        raise HTTPException(
            status_code=400,
            detail="Podcast transcript is required before audio can be regenerated.",
        )

    voice_by_speaker = {"A": voice_a_id, "B": voice_b_id}
    updated_script: list[dict[str, Any]] = []
    for raw_segment in script:
        if not isinstance(raw_segment, dict):
            raise HTTPException(status_code=400, detail="Podcast transcript contains an invalid segment.")
        speaker = raw_segment.get("speaker")
        text = raw_segment.get("text")
        if speaker not in voice_by_speaker or not isinstance(text, str) or not text.strip():
            raise HTTPException(status_code=400, detail="Podcast transcript contains an invalid segment.")
        segment = dict(raw_segment)
        segment["voice_id"] = voice_by_speaker[speaker]
        updated_script.append(segment)

    updated["script"] = updated_script
    updated["tts_provider"] = "xai"
    updated["voice_a_id"] = voice_a_id
    updated["voice_b_id"] = voice_b_id
    updated.setdefault("audio_content_type", podcast_tool._MP3_CONTENT_TYPE)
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
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=_PROGRESS_CONTRACT_ERROR_DETAIL
        ) from exc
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
        raise HTTPException(status_code=400, detail="Podcast artifact content is invalid.")

    try:
        voice_a_id = podcast_tool._voice_id(
            body.voice_a_id or artifact.content.get("voice_a_id"),
            podcast_tool._DEFAULT_VOICE_A,
        )
        voice_b_id = podcast_tool._voice_id(
            body.voice_b_id or artifact.content.get("voice_b_id"),
            podcast_tool._DEFAULT_VOICE_B,
        )
    except ToolError as exc:
        raise HTTPException(status_code=_tool_error_status(exc), detail=_tool_error_message(exc)) from exc
    language = _resolve_language(body.language)
    content = _content_with_updated_voices(
        artifact.content,
        voice_a_id=voice_a_id,
        voice_b_id=voice_b_id,
    )

    try:
        await _set_progress(artifact_id, index=1)
        execution_plan = await podcast_tool._resolve_xai_tts_execution_plan(current_user.tenant_name)
        dispatch_id = uuid.uuid4().hex
        chunks = await podcast_tool._synthesize_segments(
            content,
            execution_plan=execution_plan,
            language=language,
            tenant_id=current_user.tenant_name,
            usage_context=LLMUsageContext(
                agent_name=SYSTEM_USAGE_AGENT_NAME,
                conversation_id=artifact.conversation_id,
                call_id=f"podcast_regeneration:{dispatch_id}",
            ),
            usage_event_key_prefix=f"xai_tts:{artifact_id}:regeneration:{dispatch_id}",
        )

        await _set_progress(artifact_id, index=2)
        audio_bytes, duration_seconds = await asyncio.to_thread(podcast_tool._stitch_mp3_segments, chunks)

        await _set_progress(artifact_id, index=3)
        title = str(content.get("title") or "Podcast Episode")
        result = await ingest_bytes(
            content_bytes=audio_bytes,
            filename=f"{podcast_tool._slugify(title)}.mp3",
            content_type=podcast_tool._MP3_CONTENT_TYPE,
            agent_id="universal",
            conversation_id=artifact.conversation_id,
            tenant=current_user.tenant_name,
            source=_ACTION_SOURCE,
            uploaded_by_user_id=current_user.user_id,
            max_size_bytes=podcast_tool._MAX_PODCAST_BYTES,
        )

        content.update(
            {
                "audio_file_id": result["file_id"],
                "audio_filename": result["name"],
                "audio_content_type": result["content_type"],
                "duration_seconds": duration_seconds,
                "size_bytes": result["size"],
            }
        )
        updated = await ArtifactService.update_artifact_content_state_with_context(
            artifact_id,
            content,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
            updated_by_part_id=current_user.user_id,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

        return RegeneratePodcastEpisodeAudioResponse(
            success=True,
            message="Podcast audio regenerated successfully",
            artifact_id=artifact_id,
            audio_file_id=str(result["file_id"]),
            audio_filename=str(result["name"]),
            duration_seconds=float(duration_seconds),
            size_bytes=int(result["size"]),
            voice_a_id=voice_a_id,
            voice_b_id=voice_b_id,
        )
    except HTTPException:
        raise
    except ToolError as exc:
        message = _tool_error_message(exc)
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": message[:160]},
        )
        raise HTTPException(status_code=_tool_error_status(exc), detail=message) from exc
    except Exception:
        logger.error(
            f"Failed to regenerate podcast episode audio artifact_id={artifact_id} user_id={current_user.user_id}",
            exc_info=True,
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": "Failed to regenerate podcast audio."},
        )
        raise HTTPException(status_code=500, detail="Failed to regenerate podcast audio") from None


__all__ = [
    "RegeneratePodcastEpisodeAudioRequest",
    "RegeneratePodcastEpisodeAudioResponse",
    "regenerate_podcast_episode_audio",
]
