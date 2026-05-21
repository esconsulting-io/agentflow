"""Tool for producing inline podcast episode artifacts with xAI TTS."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import io
import os
import re
import shutil
from typing import Annotated, Any, Literal
import warnings

import httpx
from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.artifacts.progress import artifact_progress_payload, artifact_progress_state
from framework.attachments import ingest_bytes
from framework.context.tool_context import get_agent_id, get_tenant_id, get_user_id
from framework.exceptions import ToolError
from framework.llm.llm_protocol import LLMService
from framework.llm.model_registry import SupportedModelId, normalize_supported_model_id
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_api_key, resolve_tenant_model
from framework.utils.serialization import safe_json_loads

logger = get_logger()

_TOOL_NAME = "create_podcast_episode"
_ARTIFACT_TYPE = "podcast_episode"
_DEFAULT_SCRIPT_MODEL = "xai/grok-4.3"
_DEFAULT_VOICE_A = "ara"
_DEFAULT_VOICE_B = "rex"
_DEFAULT_LANGUAGE = "en"
_XAI_TTS_VOICE_IDS = ("eve", "ara", "rex", "sal", "leo")
_XAI_TTS_VOICE_LABELS = {
    "eve": "Eve - energetic and upbeat",
    "ara": "Ara - warm and friendly",
    "rex": "Rex - confident and clear",
    "sal": "Sal - smooth and balanced",
    "leo": "Leo - authoritative and strong",
}
_SOURCE_CONTEXT_LIMIT = 12000
_BRIEF_CHAR_LIMIT = 4000
_STYLE_INSTRUCTION_CHAR_LIMIT = 1000
_TITLE_CHAR_LIMIT = 140
_MAX_SCRIPT_SEGMENTS = 64
_MAX_SCRIPT_TOTAL_CHARS = 24000
_MAX_TTS_SEGMENT_CHARS = 1200
_MAX_TTS_CONCURRENCY = 4
_tts_semaphore = asyncio.Semaphore(_MAX_TTS_CONCURRENCY)
_MAX_PODCAST_BYTES = 25 * 1024 * 1024
_XAI_TTS_URL = "https://api.x.ai/v1/tts"
_MP3_CONTENT_TYPE = "audio/mpeg"
_CUSTOM_VOICE_ID_PATTERN = re.compile(r"^[a-z0-9]{8}$")

XAITTSVoiceId = Annotated[
    str,
    Field(json_schema_extra={"enum": list(_XAI_TTS_VOICE_IDS), "x-enum-labels": _XAI_TTS_VOICE_LABELS}),
]

_SCRIPT_SCHEMA = strict_json_schema(
    "podcast_episode_script",
    {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "source_summary": {"type": "string"},
        "hosts": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 2,
        },
        "ai_disclosure": {"type": "string"},
        "script": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "speaker": {"type": "string", "enum": ["A", "B"]},
                    "text": {"type": "string"},
                },
                "required": ["speaker", "text"],
                "additionalProperties": False,
            },
            "minItems": 2,
        },
    },
    ["title", "description", "source_summary", "hosts", "ai_disclosure", "script"],
)


def _progress_state(index: int, fallback_phase: str, fallback_status: str) -> dict[str, str]:
    state = artifact_progress_state(_ARTIFACT_TYPE, index=index)
    if state:
        return state
    return {"progress_phase": fallback_phase, "status_label": fallback_status}


def _progress_payload(
    artifact_id: str,
    index: int,
    fallback_phase: str,
    fallback_status: str,
    **extra: Any,
) -> dict[str, Any]:
    payload = artifact_progress_payload(artifact_id, _ARTIFACT_TYPE, index=index)
    if payload:
        payload.update(extra)
        return payload
    return {
        "type": "artifact_progress",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "phase": fallback_phase,
        "status": fallback_status,
        "status_label": fallback_status,
        **extra,
    }


async def _advance_progress(
    artifact_id: str,
    index: int,
    fallback_phase: str,
    fallback_status: str,
    **extra: Any,
) -> dict[str, Any]:
    await ArtifactService.update_artifact_state(
        artifact_id,
        {
            "stream_status": "executing",
            **_progress_state(index, fallback_phase, fallback_status),
        },
    )
    return _progress_payload(artifact_id, index, fallback_phase, fallback_status, **extra)


def _truncate(value: str | None, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[truncated]"


def _duration_minutes(value: float | int | None) -> float:
    try:
        parsed = float(value if value is not None else 3.0)
    except (TypeError, ValueError):
        parsed = 3.0
    return max(2.0, min(parsed, 10.0))


def _voice_id(value: str | None, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        normalized = value.strip().lower()
        if normalized in _XAI_TTS_VOICE_IDS or _CUSTOM_VOICE_ID_PATTERN.fullmatch(normalized):
            return normalized
        raise ToolError(
            "Unsupported xAI voice id. Use one of: "
            f"{', '.join(_XAI_TTS_VOICE_IDS)}, or an 8-character custom voice id.",
            tool_name=_TOOL_NAME,
        )
    return fallback


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-_.")
    return cleaned or "podcast-episode"


def _resolve_ffmpeg_command() -> str | None:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
    except ImportError:
        return None
    try:
        return get_ffmpeg_exe()
    except (RuntimeError, OSError) as exc:  # pragma: no cover - depends on package/runtime installation
        logger.warning(
            "Bundled FFmpeg lookup failed",
            event="podcast_episode.ffmpeg_lookup_failed",
            data={"error": str(exc)},
        )
        return None


def _audio_backend_error_message() -> str:
    return (
        "Podcast audio generation requires FFmpeg. Install ffmpeg in the runtime environment "
        "or include the imageio-ffmpeg Python package."
    )


def _ensure_audio_backend_available() -> str:
    ffmpeg_command = _resolve_ffmpeg_command()
    if not ffmpeg_command:
        raise ToolError(_audio_backend_error_message(), tool_name=_TOOL_NAME)
    return ffmpeg_command


def _configure_audio_segment_backend(AudioSegment: Any) -> None:
    ffmpeg_command = _ensure_audio_backend_available()
    AudioSegment.converter = ffmpeg_command
    AudioSegment.ffmpeg = ffmpeg_command


def _script_prompt(
    *,
    brief: str,
    source_context: str,
    title: str | None,
    duration_minutes: float,
    style_instruction: str | None,
) -> str:
    target_words = int(duration_minutes * 135)
    safe_brief = _truncate(brief, _BRIEF_CHAR_LIMIT)
    safe_title = _truncate(title, _TITLE_CHAR_LIMIT)
    safe_style = _truncate(style_instruction, _STYLE_INSTRUCTION_CHAR_LIMIT)
    title_line = f"\nRequested title: {safe_title}" if safe_title else ""
    style_line = f"\nStyle instruction: {safe_style}" if safe_style else ""
    return f"""Write a concise two-host podcast episode script for a generated Syncly audio artifact.

Return strict JSON with:
- title: short episode title
- description: one sentence describing what listeners will learn
- source_summary: one sentence naming the input basis, or an empty string
- hosts: exactly two short host names
- ai_disclosure: short disclosure that the episode was AI-generated
- script: ordered turns using speaker "A" or "B" and spoken text

Script requirements:
- Target about {target_words} spoken words for a {duration_minutes:g}-minute episode.
- Return no more than {_MAX_SCRIPT_SEGMENTS} speaker turns and {_MAX_SCRIPT_TOTAL_CHARS:,} total script characters.
- Make it conversational, specific, and useful. Avoid generic intro filler.
- Keep each turn under {_MAX_TTS_SEGMENT_CHARS} characters.
- Use only occasional xAI speech tags such as [pause], [laugh], <soft>...</soft>, or <slow>...</slow>.
- Do not include stage directions, markdown, music cues, timestamps, citations, or sound effects.
- End with a useful wrap-up rather than a promo.

Brief:
{safe_brief}{title_line}{style_line}

Source context:
{source_context or "(none)"}
"""


def _normalize_script_response(
    payload: dict[str, Any],
    *,
    title_override: str | None,
    script_model: str,
    voice_a_id: str,
    voice_b_id: str,
) -> dict[str, Any]:
    title = str(title_override or payload.get("title") or "Podcast Episode").strip() or "Podcast Episode"
    description = str(payload.get("description") or "").strip()
    source_summary = str(payload.get("source_summary") or "").strip()
    ai_disclosure = str(payload.get("ai_disclosure") or "AI-generated audio.").strip() or "AI-generated audio."

    raw_hosts = payload.get("hosts")
    hosts = [str(host).strip() for host in raw_hosts if str(host).strip()] if isinstance(raw_hosts, list) else []
    if len(hosts) < 2:
        hosts = ["Host A", "Host B"]
    hosts = hosts[:2]

    raw_script = payload.get("script")
    if not isinstance(raw_script, list):
        raise ToolError("Podcast script generation did not return a script array.", tool_name=_TOOL_NAME)
    if len(raw_script) > _MAX_SCRIPT_SEGMENTS:
        raise ToolError(
            f"Podcast script has too many speaker turns (max {_MAX_SCRIPT_SEGMENTS}).",
            tool_name=_TOOL_NAME,
        )

    voice_by_speaker = {"A": voice_a_id, "B": voice_b_id}
    segments: list[dict[str, str]] = []
    total_chars = 0
    for item in raw_script:
        if not isinstance(item, dict):
            continue
        speaker = str(item.get("speaker") or "").strip().upper()
        text = str(item.get("text") or "").strip()
        if speaker not in voice_by_speaker or not text:
            continue
        if len(text) > _MAX_TTS_SEGMENT_CHARS:
            raise ToolError(
                "Podcast script contains a turn longer than xAI TTS allows. Regenerate with shorter turns.",
                tool_name=_TOOL_NAME,
            )
        total_chars += len(text)
        if total_chars > _MAX_SCRIPT_TOTAL_CHARS:
            raise ToolError(
                f"Podcast script is too long (max {_MAX_SCRIPT_TOTAL_CHARS:,} characters).",
                tool_name=_TOOL_NAME,
            )
        segments.append(
            {
                "speaker": speaker,
                "speaker_name": hosts[0] if speaker == "A" else hosts[1],
                "text": text,
                "voice_id": voice_by_speaker[speaker],
            }
        )

    if len(segments) < 2:
        raise ToolError("Podcast script generation returned too few usable speaker turns.", tool_name=_TOOL_NAME)

    return {
        "title": title,
        "description": description or None,
        "source_summary": source_summary or None,
        "hosts": hosts,
        "script": segments,
        "ai_disclosure": ai_disclosure,
        "audio_file_id": None,
        "audio_filename": None,
        "audio_content_type": _MP3_CONTENT_TYPE,
        "duration_seconds": None,
        "size_bytes": None,
        "script_model": script_model,
        "tts_provider": "xai",
        "voice_a_id": voice_a_id,
        "voice_b_id": voice_b_id,
    }


async def _generate_script(
    *,
    brief: str,
    source_context: str | None,
    title: str | None,
    duration_minutes: float,
    style_instruction: str | None,
    script_model: str,
    allow_model_policy_fallback: bool,
    voice_a_id: str,
    voice_b_id: str,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    llm_service = ServiceRegistry.get("llm_service", LLMService)
    try:
        resolved_model = await resolve_tenant_model(
            get_tenant_id(),
            script_model,
            use_case="tool",
            allow_fallback=allow_model_policy_fallback,
        )
    except TenantModelPolicyError as exc:
        raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc
    effective_script_model = resolved_model.model
    prompt = _script_prompt(
        brief=brief,
        source_context=_truncate(source_context, _SOURCE_CONTEXT_LIMIT),
        title=title,
        duration_minutes=duration_minutes,
        style_instruction=style_instruction,
    )
    llm_config = {
        "model": effective_script_model,
        "temperature": 0.7,
        "max_tokens": 12000,
        "response_format": _SCRIPT_SCHEMA,
    }
    messages = [{"role": "user", "content": prompt}]
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=False)
    try:
        completion = await llm_service.create_chat_completion(
            messages=params.messages,
            model=params.model,
            temperature=params.temperature,
            max_tokens=llm_config["max_tokens"],
            response_format=params.response_format,
            stream=False,
            reasoning_effort=reasoning_effort,
            tenant_id=get_tenant_id(),
            model_use_case="tool",
            allow_model_policy_fallback=False,
        )
    except TenantModelPolicyError as exc:
        raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc

    content = completion.choices[0].message.content if completion and completion.choices else ""
    parsed = safe_json_loads(content, fallback=None, context="podcast_episode_generation")
    if not isinstance(parsed, dict):
        raise ToolError("Podcast script generation did not return a JSON object.", tool_name=_TOOL_NAME)
    return _normalize_script_response(
        parsed,
        title_override=title,
        script_model=effective_script_model,
        voice_a_id=voice_a_id,
        voice_b_id=voice_b_id,
    )


async def _resolve_xai_api_key(tenant_id: str | None) -> str:
    try:
        api_key = await resolve_tenant_api_key(tenant_id, _DEFAULT_SCRIPT_MODEL)
    except RuntimeError as exc:
        raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc
    api_key = api_key or os.getenv("XAI_API_KEY")
    if not api_key:
        raise ToolError("xAI API key is required to generate podcast audio.", tool_name=_TOOL_NAME)
    return api_key


async def _synthesize_segment(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    text: str,
    voice_id: str,
    language: str,
) -> bytes:
    response = await client.post(
        _XAI_TTS_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "text": text,
            "voice_id": voice_id,
            "language": language,
            "output_format": {"codec": "mp3", "sample_rate": 24000, "bit_rate": 128000},
        },
    )
    if response.status_code != 200:
        raise ToolError(
            f"xAI TTS request failed with status {response.status_code}.",
            tool_name=_TOOL_NAME,
            is_retryable=response.status_code in {429, 500, 503},
        )
    if not response.content:
        raise ToolError("xAI TTS returned empty audio.", tool_name=_TOOL_NAME)
    return response.content


async def _synthesize_segments(content: dict[str, Any], *, api_key: str, language: str) -> list[bytes]:
    segments = content["script"]
    if not isinstance(segments, list) or len(segments) > _MAX_SCRIPT_SEGMENTS:
        raise ToolError(
            f"Podcast script has too many speaker turns (max {_MAX_SCRIPT_SEGMENTS}).",
            tool_name=_TOOL_NAME,
        )

    timeout = httpx.Timeout(90.0, connect=10.0)

    async with httpx.AsyncClient(timeout=timeout) as client:

        async def _run_segment(segment: dict[str, Any]) -> bytes:
            async with _tts_semaphore:
                return await _synthesize_segment(
                    client,
                    api_key=api_key,
                    text=segment["text"],
                    voice_id=segment["voice_id"],
                    language=language,
                )

        return await asyncio.gather(*(_run_segment(segment) for segment in segments))


def _stitch_mp3_segments(chunks: list[bytes]) -> tuple[bytes, float]:
    if not chunks:
        raise ToolError("No audio segments were generated.", tool_name=_TOOL_NAME)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv", category=RuntimeWarning)
            from pydub import AudioSegment
    except ImportError as exc:  # pragma: no cover - dependency is installed in the app environment
        raise ToolError("pydub is required to stitch podcast audio.", tool_name=_TOOL_NAME) from exc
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
        raise ToolError(_audio_backend_error_message(), tool_name=_TOOL_NAME) from exc
    return output.getvalue(), len(combined) / 1000


@tool(
    agent=MAIN_AGENT_NAME,
    name=_TOOL_NAME,
    label="Create Podcast Episode",
    description=(
        "Create a durable inline podcast episode artifact with generated MP3 audio and a transcript. "
        "Use for short briefing, explainer, recap, or narrative audio up to 10 minutes."
    ),
    tags=["artifact", "audio", "podcast", "tts"],
    group="Agent Capabilities",
    icon="waveform-lines",
)
async def create_podcast_episode(
    brief: str,
    source_context: str | None = None,
    title: str | None = None,
    duration_minutes: float = 3.0,
    style_instruction: str | None = None,
    script_model: SupportedModelId | None = None,
    voice_a_id: XAITTSVoiceId | None = None,
    voice_b_id: XAITTSVoiceId | None = None,
    language: str = _DEFAULT_LANGUAGE,
    format: Literal["two_host_dialogue"] = "two_host_dialogue",
    **kwargs: Any,
) -> AsyncGenerator[Any, None]:
    """
    Create a podcast episode artifact.

    Args:
        brief: What the podcast episode should explain or summarize.
        source_context: Optional source material to ground the script.
        title: Optional episode title.
        duration_minutes: Target duration, clamped to 2-10 minutes.
        style_instruction: Optional tone or format direction.
        script_model: Optional supported model id for script writing. Defaults
            to xai/grok-4.3 and may be remapped by tenant policy only when omitted.
        voice_a_id: Optional xAI voice id for host A. Built-ins: eve, ara, rex, sal, leo.
            Valid 8-character custom voice ids are also accepted.
        voice_b_id: Optional xAI voice id for host B. Built-ins: eve, ara, rex, sal, leo.
            Valid 8-character custom voice ids are also accepted.
        language: BCP-47 language code for xAI TTS.
        format: Reserved for future formats. V1 supports two_host_dialogue.
    """
    if format != "two_host_dialogue":
        raise ToolError("Only format='two_host_dialogue' is supported for podcast episodes.", tool_name=_TOOL_NAME)
    if not isinstance(brief, str) or not brief.strip():
        raise ToolError("brief is required.", tool_name=_TOOL_NAME)

    conversation_id = kwargs.get("conversation_id")
    message_id = kwargs.get("message_id")
    if not conversation_id or not message_id:
        raise ToolError(f"{_TOOL_NAME} requires conversation_id and message_id.", tool_name=_TOOL_NAME)

    tenant = get_tenant_id()
    if not tenant:
        raise ToolError("Tenant context is required to create podcast episodes.", tool_name=_TOOL_NAME)

    explicit_script_model = isinstance(script_model, str) and script_model.strip()
    try:
        selected_script_model = (
            normalize_supported_model_id(script_model, field_name="script_model", allow_none=False)
            if explicit_script_model
            else _DEFAULT_SCRIPT_MODEL
        )
    except ValueError as exc:
        raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc
    if selected_script_model is None:
        selected_script_model = _DEFAULT_SCRIPT_MODEL

    _ensure_audio_backend_available()

    target_duration = _duration_minutes(duration_minutes)
    host_a_voice = _voice_id(voice_a_id, _DEFAULT_VOICE_A)
    host_b_voice = _voice_id(voice_b_id, _DEFAULT_VOICE_B)
    normalized_language = language.strip() if isinstance(language, str) and language.strip() else _DEFAULT_LANGUAGE

    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_ARTIFACT_TYPE,
        content={
            "title": title or "Podcast Episode",
            "description": None,
            "source_summary": None,
            "hosts": [],
            "script": [],
            "ai_disclosure": "AI-generated audio.",
            "audio_file_id": None,
            "audio_filename": None,
            "audio_content_type": _MP3_CONTENT_TYPE,
            "duration_seconds": None,
            "size_bytes": None,
            "script_model": selected_script_model,
            "tts_provider": "xai",
            "voice_a_id": host_a_voice,
            "voice_b_id": host_b_voice,
        },
        created_by_part_id=message_id,
        state={
            "stream_status": "in_progress",
            **_progress_state(0, "script", "Writing the episode script..."),
        },
    )
    artifact_id = artifact.id
    yield _progress_payload(artifact_id, 0, "script", "Writing the episode script...")

    try:
        content = await _generate_script(
            brief=brief,
            source_context=source_context,
            title=title,
            duration_minutes=target_duration,
            style_instruction=style_instruction,
            script_model=selected_script_model,
            allow_model_policy_fallback=not explicit_script_model,
            voice_a_id=host_a_voice,
            voice_b_id=host_b_voice,
            reasoning_effort=kwargs.get("reasoning_effort"),
        )
        await ArtifactService.update_artifact_content(artifact_id, content, message_id)

        yield await _advance_progress(
            artifact_id,
            1,
            "voiceover",
            "Recording the voiceover...",
            segment_count=len(content["script"]),
        )
        api_key = await _resolve_xai_api_key(tenant)
        chunks = await _synthesize_segments(content, api_key=api_key, language=normalized_language)

        yield await _advance_progress(artifact_id, 2, "stitching", "Stitching the audio...")
        audio_bytes, duration_seconds = await asyncio.to_thread(_stitch_mp3_segments, chunks)

        yield await _advance_progress(artifact_id, 3, "saving", "Saving the MP3...")
        filename = f"{_slugify(content['title'])}.mp3"
        result = await ingest_bytes(
            content_bytes=audio_bytes,
            filename=filename,
            content_type=_MP3_CONTENT_TYPE,
            agent_id=get_agent_id() or "universal",
            conversation_id=conversation_id,
            tenant=tenant,
            source="podcast_audio",
            uploaded_by_user_id=get_user_id(),
            max_size_bytes=_MAX_PODCAST_BYTES,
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
        await ArtifactService.update_artifact_content(artifact_id, content, message_id)
        yield await _advance_progress(
            artifact_id,
            4,
            "ready",
            "Podcast episode ready.",
            duration_seconds=duration_seconds,
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
        )
    except Exception as exc:
        logger.warning(
            "Podcast episode creation failed",
            event="podcast_episode.creation_failed",
            data={"artifact_id": artifact_id, "error": str(exc)},
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": str(exc)[:160]},
        )
        raise

    yield {
        "type": "podcast_episode_result",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "title": content["title"],
        "audio_file_id": content["audio_file_id"],
        "duration_seconds": content["duration_seconds"],
    }
