"""Server-side audio for podcast_episode artifacts: xAI TTS per script turn, MP3 stitching and storage."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import io
import re
import shutil
from typing import Any
import uuid
import warnings

import httpx

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import ArtifactBackendActionRoute
from agentflow_core.artifacts.progress import require_artifact_progress_state
from agentflow_core.attachments import ingest_bytes
from agentflow_core.context.tool_context import get_tenant_id, get_user_id
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party.xai_tts_service import (
    XAITTSExecutionPlan,
    resolve_xai_tts_execution_plan,
    synthesize_xai_tts_segment,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.http_client import create_http_client


async def mark_artifact_cancelled(artifact_id: str) -> None:
    """Persist the shared cancelled state for streaming artifact tools."""
    await ArtifactService.update_artifact_state(
        artifact_id,
        {"stream_status": "cancelled", "status_label": "Cancelled", "progress_phase": None},
    )


logger = get_logger()

ARTIFACT_TYPE = "podcast_episode"
REGENERATE_AUDIO_ROUTE = ArtifactBackendActionRoute(
    method="POST", path="/artifacts/{artifact_id}/podcast-episode/regenerate"
)
DEFAULT_VOICE_A = "ara"
DEFAULT_VOICE_B = "rex"
DEFAULT_LANGUAGE = "en"
MAX_SCRIPT_SEGMENTS = 64
MAX_SCRIPT_TOTAL_CHARS = 24000
MAX_TTS_SEGMENT_CHARS = 1200
MAX_PODCAST_BYTES = 25 * 1024 * 1024
MP3_CONTENT_TYPE = "audio/mpeg"
TTS_HTTP_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
STATUS_LABEL_MAX_CHARS = 160
LANGUAGE_CODE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")

_MAX_TTS_CONCURRENCY = 4
_tts_semaphore = asyncio.Semaphore(_MAX_TTS_CONCURRENCY)
_TTS_TOTAL_TIMEOUT_SECONDS = 420.0
_CUSTOM_VOICE_ID_PATTERN = re.compile(r"^[a-z0-9]{8}$")
_VOICEOVER_PHASE, _STITCHING_PHASE, _SAVING_PHASE = 1, 2, 3
_COMPLETE_STATE = {"stream_status": "complete", "status_label": None, "progress_phase": None}
_UNEXPECTED_FAILURE_LABEL = "Podcast audio could not be generated."


@dataclass(frozen=True, slots=True)
class XAITTSVoice:
    """A built-in xAI TTS voice: its id, proper-case name, and short description."""

    id: str
    label: str
    description: str


XAI_TTS_VOICES: tuple[XAITTSVoice, ...] = (
    XAITTSVoice("eve", "Eve", "energetic and upbeat"),
    XAITTSVoice("ara", "Ara", "warm and friendly"),
    XAITTSVoice("rex", "Rex", "confident and clear"),
    XAITTSVoice("sal", "Sal", "smooth and balanced"),
    XAITTSVoice("leo", "Leo", "authoritative and strong"),
)
XAI_TTS_VOICE_IDS = tuple(voice.id for voice in XAI_TTS_VOICES)
UNSUPPORTED_VOICE_MESSAGE = (
    f"Unsupported xAI voice id. Use one of: {', '.join(XAI_TTS_VOICE_IDS)}, or an 8-character custom voice id."
)
UNSUPPORTED_LANGUAGE_MESSAGE = "language must be a valid BCP-47 language code, such as 'en' or 'en-US'."


def is_supported_voice_id(value: object) -> bool:
    return isinstance(value, str) and (value in XAI_TTS_VOICE_IDS or bool(_CUSTOM_VOICE_ID_PATTERN.fullmatch(value)))


def voice_id(value: str | None, fallback: str) -> str:
    """The requested voice, or ``fallback`` when none was requested; an unsupported voice raises."""
    if value is None:
        return fallback
    if not is_supported_voice_id(value):
        raise ToolError(UNSUPPORTED_VOICE_MESSAGE, tool_name=ARTIFACT_TYPE)
    return value


def language_code(value: str) -> str:
    if not isinstance(value, str) or not LANGUAGE_CODE_PATTERN.fullmatch(value):
        raise ToolError(UNSUPPORTED_LANGUAGE_MESSAGE, tool_name=ARTIFACT_TYPE)
    return value


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-_.")
    return cleaned or "podcast-episode"


def _resolve_ffmpeg_command() -> str | None:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        from imageio_ffmpeg import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: optional podcast audio dependency
            get_ffmpeg_exe,
        )
    except ImportError:
        return None
    try:
        return get_ffmpeg_exe()
    except (RuntimeError, OSError) as exc:  # pragma: no cover - depends on package/runtime installation
        logger.warning(
            "Bundled FFmpeg lookup failed",
            event="podcast_episode.ffmpeg_lookup_failed",
            data={"error": redact_text(str(exc))},
        )
        return None


def _audio_backend_error_message() -> str:
    return (
        "Podcast audio generation requires FFmpeg. Install ffmpeg in the runtime environment "
        "or include the imageio-ffmpeg Python package."
    )


def _configure_audio_segment_backend(AudioSegment: Any) -> None:
    ffmpeg_command = _resolve_ffmpeg_command()
    if not ffmpeg_command:
        raise ToolError(_audio_backend_error_message(), tool_name=ARTIFACT_TYPE)
    AudioSegment.converter = ffmpeg_command
    AudioSegment.ffmpeg = ffmpeg_command


async def synthesize_segments(
    content: dict[str, Any],
    *,
    execution_plan: XAITTSExecutionPlan,
    language: str,
    tenant_id: str,
    usage_context: LLMUsageContext,
    usage_event_key_prefix: str,
) -> list[bytes]:
    segments = content["script"]
    if not isinstance(segments, list) or len(segments) > MAX_SCRIPT_SEGMENTS:
        raise ToolError(
            f"Podcast script has too many speaker turns (max {MAX_SCRIPT_SEGMENTS}).",
            tool_name=ARTIFACT_TYPE,
        )

    async with create_http_client(timeout=TTS_HTTP_TIMEOUT) as client:

        async def _run_segment(index: int, segment: dict[str, Any]) -> bytes:
            async with _tts_semaphore:
                # xAI TTS does not return a durable request id. The UUID identifies this
                # actual paid dispatch so a later retry cannot collide with it.
                usage_event_key = f"{usage_event_key_prefix}:segment:{index}:{uuid.uuid4().hex}"
                return await synthesize_xai_tts_segment(
                    client,
                    api_key=execution_plan.api_key,
                    text=segment["text"],
                    voice_id=segment["voice_id"],
                    language=language,
                    tenant_id=tenant_id,
                    usage_context=usage_context,
                    usage_event_key=usage_event_key,
                    execution_plan=execution_plan,
                )

        tasks = [asyncio.create_task(_run_segment(index, segment)) for index, segment in enumerate(segments)]
        try:
            done, pending = await asyncio.wait(
                tasks,
                timeout=_TTS_TOTAL_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_EXCEPTION,
            )
            first_error: BaseException | None = None
            for task in done:
                if not task.cancelled():
                    first_error = task.exception()
                    if first_error is not None:
                        break

            if first_error is not None:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                raise first_error

            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise ToolError(
                    f"xAI TTS generation timed out after {_TTS_TOTAL_TIMEOUT_SECONDS:g} seconds.",
                    tool_name=ARTIFACT_TYPE,
                    is_retryable=True,
                )

            return [task.result() for task in tasks]
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 — cancel sibling TTS tasks before surfacing provider errors
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


def stitch_mp3_segments(chunks: list[bytes]) -> tuple[bytes, float]:
    if not chunks:
        raise ToolError("No audio segments were generated.", tool_name=ARTIFACT_TYPE)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv", category=RuntimeWarning)
            from pydub import AudioSegment  # noqa: PLC0415  # LAYER-1[optional-sdk]: optional podcast audio dependency
    except ImportError as exc:  # pragma: no cover - dependency is installed in the app environment
        raise ToolError("pydub is required to stitch podcast audio.", tool_name=ARTIFACT_TYPE) from exc
    _configure_audio_segment_backend(AudioSegment)

    try:
        combined = AudioSegment.empty()
        silence = AudioSegment.silent(duration=350)
        for index, chunk in enumerate(chunks):
            combined += AudioSegment.from_file(io.BytesIO(chunk), format="mp3", codec="mp3")
            if index < len(chunks) - 1:
                combined += silence
        if len(combined) > 600:
            combined = combined.fade_in(120).fade_out(220)

        output = io.BytesIO()
        combined.export(output, format="mp3", bitrate="128k")
    except FileNotFoundError as exc:
        raise ToolError(_audio_backend_error_message(), tool_name=ARTIFACT_TYPE) from exc
    return output.getvalue(), len(combined) / 1000


async def record_episode_audio(
    content: dict[str, Any],
    *,
    conversation_id: str,
    language: str,
    tenant_id: str,
    agent_id: str,
    uploaded_by_user_id: str | None,
    usage_context: LLMUsageContext,
    usage_event_key_prefix: str,
    advance: Callable[[int], Awaitable[None]],
) -> dict[str, Any]:
    """Synthesize, stitch and store the episode's MP3; return the server-managed audio content fields.

    ``advance(index)`` records each progress phase on the artifact before its step runs.
    """
    await advance(_VOICEOVER_PHASE)
    execution_plan = await resolve_xai_tts_execution_plan(tenant_id)
    chunks = await synthesize_segments(
        content,
        execution_plan=execution_plan,
        language=language,
        tenant_id=tenant_id,
        usage_context=usage_context,
        usage_event_key_prefix=usage_event_key_prefix,
    )
    await advance(_STITCHING_PHASE)
    audio_bytes, duration_seconds = await asyncio.to_thread(stitch_mp3_segments, chunks)
    await advance(_SAVING_PHASE)
    result = await ingest_bytes(
        content_bytes=audio_bytes,
        filename=f"{slugify(content['title'])}.mp3",
        content_type=MP3_CONTENT_TYPE,
        agent_id=agent_id,
        conversation_id=conversation_id,
        tenant=tenant_id,
        source="podcast_audio",
        uploaded_by_user_id=uploaded_by_user_id,
        max_size_bytes=MAX_PODCAST_BYTES,
    )
    return {
        "audio_file_id": result["file_id"],
        "audio_filename": result["name"],
        "audio_content_type": result["content_type"],
        "duration_seconds": duration_seconds,
        "size_bytes": result["size"],
    }


async def record_authored_episode_audio(artifact: ArtifactData) -> None:
    """Record the audio of a newly authored episode and move the artifact to its terminal state.

    A failure is stored on the artifact as ``stream_status="error"`` with a redacted user-facing label; a
    cancellation (process shutdown) stores the shared cancelled state.
    """
    artifact_id = artifact.id
    tenant_id = get_tenant_id()
    if not tenant_id:
        raise RuntimeError(f"Podcast artifact {artifact_id} was created without a tenant context")
    dispatch_id = uuid.uuid4().hex

    async def _advance(index: int) -> None:
        updated = await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "executing", **require_artifact_progress_state(ARTIFACT_TYPE, index=index)},
        )
        if updated is None:
            raise RuntimeError(f"Podcast artifact {artifact_id} disappeared while its audio was recorded")

    try:
        source_part_id = artifact.created_by_part_id
        if source_part_id is None:
            raise RuntimeError(f"Podcast artifact {artifact_id} has no creating conversation part")
        audio = await record_episode_audio(
            artifact.content,
            conversation_id=artifact.conversation_id,
            language=artifact.content["language"],
            tenant_id=tenant_id,
            agent_id=get_agent_id() or "universal",
            uploaded_by_user_id=get_user_id(),
            usage_context=LLMUsageContext(
                agent_id=get_agent_id(),
                conversation_id=artifact.conversation_id,
                call_id=f"podcast_audio:{dispatch_id}",
            ),
            usage_event_key_prefix=f"xai_tts:{artifact_id}:audio:{dispatch_id}",
            advance=_advance,
        )
        completed = await ArtifactService.update_artifact_content_state_with_context(
            artifact_id,
            {**artifact.content, **audio},
            _COMPLETE_STATE,
            source_part_id,
            server_managed_write=True,
        )
        if completed is None:
            raise RuntimeError(f"Podcast artifact {artifact_id} disappeared before its audio was saved")
    except asyncio.CancelledError:
        await mark_artifact_cancelled(artifact_id)
        raise
    except ToolError as exc:
        label = redact_text(exc.message, max_chars=STATUS_LABEL_MAX_CHARS)
        logger.warning(
            "Podcast audio recording failed",
            event="podcast_episode.audio_failed",
            data={"artifact_id": artifact_id, "error": label},
        )
        await ArtifactService.update_artifact_state(artifact_id, {"stream_status": "error", "status_label": label})
    except Exception:  # noqa: BLE001 - the background step owns the artifact's terminal state
        logger.error(
            f"Podcast audio recording failed artifact_id={artifact_id}",
            event="podcast_episode.audio_failed",
            exc_info=True,
        )
        await ArtifactService.update_artifact_state(
            artifact_id, {"stream_status": "error", "status_label": _UNEXPECTED_FAILURE_LABEL}
        )
