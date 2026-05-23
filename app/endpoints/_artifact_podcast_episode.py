"""Podcast episode artifact action helpers."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import RequireArtifact
from app.middleware.auth0_middleware import Auth0User
from framework.attachments import ingest_bytes
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from tools.internal import podcast_episode as podcast_tool

logger = get_logger()

_ARTIFACT_TYPE = "podcast_episode"
_ACTION_SOURCE = "podcast_audio"
_READY_STATUS = "Podcast episode ready."


class RegeneratePodcastEpisodeAudioRequest(BaseModel):
    """Request body for re-synthesizing a podcast episode's audio."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    voice_a_id: str | None = Field(default=None, max_length=64)
    voice_b_id: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=24)

    @field_validator("voice_a_id", "voice_b_id", "language", mode="before")
    @classmethod
    def _strip_optional(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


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


def _clean_language(value: str | None) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else podcast_tool._DEFAULT_LANGUAGE


def _tool_error_message(exc: ToolError) -> str:
    raw = getattr(exc, "message", None) or str(exc)
    return redact_text(raw, max_chars=200)


def _tool_error_status(exc: ToolError) -> int:
    message = _tool_error_message(exc).lower()
    if "unsupported" in message or "too many" in message or "too long" in message or "requires" in message:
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
        speaker = str(raw_segment.get("speaker") or "").strip().upper()
        text = str(raw_segment.get("text") or "").strip()
        if speaker not in voice_by_speaker or not text:
            raise HTTPException(status_code=400, detail="Podcast transcript contains an invalid segment.")
        segment = dict(raw_segment)
        segment["speaker"] = speaker
        segment["text"] = text
        segment["voice_id"] = voice_by_speaker[speaker]
        updated_script.append(segment)

    updated["script"] = updated_script
    updated["tts_provider"] = "xai"
    updated["voice_a_id"] = voice_a_id
    updated["voice_b_id"] = voice_b_id
    updated.setdefault("audio_content_type", podcast_tool._MP3_CONTENT_TYPE)
    return updated


async def _set_progress(artifact_id: str, *, index: int, phase: str, status: str) -> None:
    await ArtifactService.update_artifact_state(
        artifact_id,
        {
            "stream_status": "executing",
            **podcast_tool._progress_state(index, phase, status),
        },
    )


async def _write_artifact_context_best_effort(artifact: ArtifactData) -> None:
    try:
        from framework.artifacts.context_writer import write_artifact_context

        await write_artifact_context(
            conversation_id=artifact.conversation_id,
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            content=artifact.content if isinstance(artifact.content, dict) else {},
            state=artifact.state if isinstance(artifact.state, dict) else {},
        )
    except (RuntimeError, OSError) as exc:
        logger.warning(f"Failed to write podcast artifact context for {artifact.id}: {exc}")


async def regenerate_podcast_episode_audio(
    *,
    artifact_id: str,
    body: RegeneratePodcastEpisodeAudioRequest,
    current_user: Auth0User,
    require_artifact: RequireArtifact,
) -> RegeneratePodcastEpisodeAudioResponse:
    """Re-synthesize an existing podcast episode artifact with selected voices."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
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
    language = _clean_language(body.language)
    content = _content_with_updated_voices(
        artifact.content,
        voice_a_id=voice_a_id,
        voice_b_id=voice_b_id,
    )

    try:
        await _set_progress(artifact_id, index=1, phase="voiceover", status="Recording the voiceover...")
        api_key = await podcast_tool._resolve_xai_api_key(current_user.tenant_name)
        chunks = await podcast_tool._synthesize_segments(content, api_key=api_key, language=language)

        await _set_progress(artifact_id, index=2, phase="stitching", status="Stitching the audio...")
        audio_bytes, duration_seconds = await asyncio.to_thread(podcast_tool._stitch_mp3_segments, chunks)

        await _set_progress(artifact_id, index=3, phase="saving", status="Saving the MP3...")
        title = str(content.get("title") or "Podcast Episode")
        result = await ingest_bytes(
            content_bytes=audio_bytes,
            filename=f"{podcast_tool._slugify(title)}.mp3",
            content_type=podcast_tool._MP3_CONTENT_TYPE,
            agent_id="universal",
            conversation_id=artifact.conversation_id,
            tenant=current_user.tenant_name,
            source=_ACTION_SOURCE,
            uploaded_by_user_id=current_user.auth0_user_id,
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
        updated = await ArtifactService.update_artifact_content(
            artifact_id,
            content,
            updated_by_part_id=current_user.auth0_user_id,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

        await _set_progress(artifact_id, index=4, phase="ready", status=_READY_STATUS)
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
        )
        await _write_artifact_context_best_effort(updated)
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
            "Failed to regenerate podcast episode audio "
            f"artifact_id={artifact_id} user_id={current_user.auth0_user_id}",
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
