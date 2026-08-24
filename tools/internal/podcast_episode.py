"""Tool for producing durable podcast episode artifacts with xAI TTS."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
import io
import math
import re
import shutil
from typing import Annotated, Any
import uuid
import warnings

import httpx
from pydantic import Field

from artifacts.podcast_episode.progress import PODCAST_EPISODE_PROGRESS_UPDATES as _PODCAST_EPISODE_PROGRESS_UPDATES
from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import ToolRuntimeContext, tool
from framework.artifacts.progress import (
    advance_artifact_progress,
    mark_artifact_cancelled,
    require_artifact_progress_payload,
    require_artifact_progress_state,
    truncate_artifact_text,
    validate_artifact_text_limit,
)
from framework.attachments import ingest_bytes
from framework.context.tool_context import get_agent_id, get_tenant_id, get_user_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import SupportedModelId, background_reasoning_for_model, normalize_supported_model_id
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.observability.usage_context import LLMUsageContext
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import (
    TenantModelPolicyError,
    resolve_tenant_model,
)
from framework.services.xai_tts_service import (
    XAITTSExecutionPlan as _XAITTSExecutionPlan,
    resolve_xai_tts_execution_plan as _resolve_xai_tts_execution_plan,
    synthesize_xai_tts_segment as _synthesize_segment,
)
from framework.utils.serialization import safe_json_loads

logger = get_logger()

_TOOL_NAME = "create_podcast_episode"
_ARTIFACT_TYPE = "podcast_episode"
_DEFAULT_SCRIPT_MODEL = "xai/grok-4.3"
_DEFAULT_VOICE_A = "ara"
_DEFAULT_VOICE_B = "rex"
_DEFAULT_LANGUAGE = "en"


@dataclass(frozen=True, slots=True)
class XAITTSVoice:
    """A built-in xAI TTS voice: its id, proper-case name, and short description."""

    id: str
    label: str
    description: str


_XAI_TTS_VOICES: tuple[XAITTSVoice, ...] = (
    XAITTSVoice("eve", "Eve", "energetic and upbeat"),
    XAITTSVoice("ara", "Ara", "warm and friendly"),
    XAITTSVoice("rex", "Rex", "confident and clear"),
    XAITTSVoice("sal", "Sal", "smooth and balanced"),
    XAITTSVoice("leo", "Leo", "authoritative and strong"),
)
_XAI_TTS_VOICE_IDS = tuple(voice.id for voice in _XAI_TTS_VOICES)
_XAI_TTS_VOICE_LABELS = {voice.id: f"{voice.label} - {voice.description}" for voice in _XAI_TTS_VOICES}
_SOURCE_CONTEXT_LIMIT = 12000
_BRIEF_CHAR_LIMIT = 4000
_STYLE_INSTRUCTION_CHAR_LIMIT = 1000
_TITLE_CHAR_LIMIT = 140
_MAX_SCRIPT_SEGMENTS = 64
_MAX_SCRIPT_TOTAL_CHARS = 24000
_MAX_TTS_SEGMENT_CHARS = 1200
_MAX_TTS_CONCURRENCY = 4
_tts_semaphore = asyncio.Semaphore(_MAX_TTS_CONCURRENCY)
_TTS_TOTAL_TIMEOUT_SECONDS = 420.0
_TTS_HTTP_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
_MAX_PODCAST_BYTES = 25 * 1024 * 1024
_MP3_CONTENT_TYPE = "audio/mpeg"
_CUSTOM_VOICE_ID_PATTERN = re.compile(r"^[a-z0-9]{8}$")
_LANGUAGE_CODE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")

XAITTSVoiceId = Annotated[
    str,
    Field(json_schema_extra={"enum": list(_XAI_TTS_VOICE_IDS), "x-enum-labels": _XAI_TTS_VOICE_LABELS}),
]


PodcastDurationMinutes = Annotated[
    float,
    Field(ge=2.0, le=10.0, description="Target podcast duration in minutes."),
]
LanguageCode = Annotated[
    str,
    Field(pattern=_LANGUAGE_CODE_PATTERN.pattern, description="BCP-47 language code for xAI TTS."),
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


def _duration_minutes(value: float | int | None) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ToolError("duration_minutes must be a number between 2 and 10.", tool_name=_TOOL_NAME)
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 2.0 or parsed > 10.0:
        raise ToolError("duration_minutes must be between 2 and 10.", tool_name=_TOOL_NAME)
    return parsed


def _language_code(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError("language must be a valid BCP-47 language code, such as 'en' or 'en-US'.", tool_name=_TOOL_NAME)
    if not _LANGUAGE_CODE_PATTERN.fullmatch(value):
        raise ToolError("language must be a valid BCP-47 language code, such as 'en' or 'en-US'.", tool_name=_TOOL_NAME)
    return value


def _voice_id(value: str | None, fallback: str) -> str:
    if value is None:
        return fallback
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError(
            "Unsupported xAI voice id. Use one of: "
            f"{', '.join(_XAI_TTS_VOICE_IDS)}, or an 8-character custom voice id.",
            tool_name=_TOOL_NAME,
        )
    if value in _XAI_TTS_VOICE_IDS or _CUSTOM_VOICE_ID_PATTERN.fullmatch(value):
        return value
    raise ToolError(
        f"Unsupported xAI voice id. Use one of: {', '.join(_XAI_TTS_VOICE_IDS)}, or an 8-character custom voice id.",
        tool_name=_TOOL_NAME,
    )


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
            data={"error": redact_text(str(exc))},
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
    # truncate_artifact_text includes its marker inside each cap, so these
    # prompt fragments never exceed their declared character limits.
    validate_artifact_text_limit(_BRIEF_CHAR_LIMIT, owner_label="podcast_episode._BRIEF_CHAR_LIMIT")
    validate_artifact_text_limit(_TITLE_CHAR_LIMIT, owner_label="podcast_episode._TITLE_CHAR_LIMIT")
    validate_artifact_text_limit(
        _STYLE_INSTRUCTION_CHAR_LIMIT,
        owner_label="podcast_episode._STYLE_INSTRUCTION_CHAR_LIMIT",
    )
    safe_brief = truncate_artifact_text(brief, _BRIEF_CHAR_LIMIT)
    safe_title = truncate_artifact_text(title, _TITLE_CHAR_LIMIT)
    safe_style = truncate_artifact_text(style_instruction, _STYLE_INSTRUCTION_CHAR_LIMIT)
    title_line = f"\nRequested title: {safe_title}" if safe_title else ""
    style_line = f"\nStyle instruction: {safe_style}" if safe_style else ""
    return f"""Write a concise two-host podcast episode script for a generated AgentFlow audio artifact.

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
- Lead with the point: state what the listener should take away within the first two turns, not after a warm-up.
- Keep turns short and spoken: write what a person would say aloud, not a paragraph read from a page.
- Ground every claim in the source context. Cite specific facts and say why each one matters.
- Do not invent data, manufacture certainty the source does not support, or pad with filler banter.
- Keep each turn under {_MAX_TTS_SEGMENT_CHARS} characters.
- Use xAI speech tags sparingly: [pause], [laugh], <soft>...</soft>, <slow>...</slow>.
- Do not include stage directions, markdown, music cues, timestamps, citations, or sound effects.
- End with a useful wrap-up rather than a promo.

Brief:
{safe_brief}{title_line}{style_line}

Source context:
{source_context or "(none)"}
"""


def _script_response_payload(
    payload: dict[str, Any],
    *,
    title_override: str | None,
    script_model: str,
    voice_a_id: str,
    voice_b_id: str,
) -> dict[str, Any]:
    if title_override is not None and not isinstance(title_override, str):
        raise ToolError("Podcast title override must be a string.", tool_name=_TOOL_NAME)
    raw_title = title_override if isinstance(title_override, str) and title_override.strip() else payload.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise ToolError("Podcast script title must be a string.", tool_name=_TOOL_NAME)
    title = raw_title.strip()

    description_value = payload.get("description")
    if not isinstance(description_value, str):
        raise ToolError("Podcast script description must be a string.", tool_name=_TOOL_NAME)
    description = description_value.strip()

    source_summary_value = payload.get("source_summary")
    if not isinstance(source_summary_value, str):
        raise ToolError("Podcast script source_summary must be a string.", tool_name=_TOOL_NAME)
    source_summary = source_summary_value.strip()

    ai_disclosure_value = payload.get("ai_disclosure")
    if not isinstance(ai_disclosure_value, str):
        raise ToolError("Podcast script ai_disclosure must be a string.", tool_name=_TOOL_NAME)
    ai_disclosure = ai_disclosure_value.strip()
    if not ai_disclosure:
        raise ToolError("Podcast script ai_disclosure must be a non-empty string.", tool_name=_TOOL_NAME)

    raw_hosts = payload.get("hosts")
    if (
        not isinstance(raw_hosts, list)
        or len(raw_hosts) != 2
        or not all(isinstance(host, str) and host.strip() for host in raw_hosts)
    ):
        raise ToolError("Podcast script hosts must contain exactly two non-empty strings.", tool_name=_TOOL_NAME)
    hosts = [host.strip() for host in raw_hosts]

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
            raise ToolError("Podcast script turns must be objects.", tool_name=_TOOL_NAME)
        speaker = item.get("speaker")
        text_value = item.get("text")
        if speaker not in voice_by_speaker:
            raise ToolError("Podcast script speaker must be exactly 'A' or 'B'.", tool_name=_TOOL_NAME)
        if not isinstance(text_value, str) or not text_value.strip():
            raise ToolError("Podcast script text must be a non-empty string.", tool_name=_TOOL_NAME)
        text = text_value.strip()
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
) -> dict[str, Any]:
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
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
        source_context=truncate_artifact_text(source_context, _SOURCE_CONTEXT_LIMIT),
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
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(params.model),
            tenant_id=get_tenant_id(),
            allow_model_policy_fallback=False,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
    except TenantModelPolicyError as exc:
        raise ToolError(str(exc), tool_name=_TOOL_NAME) from exc

    content = completion.choices[0].message.content if completion and completion.choices else ""
    parsed = safe_json_loads(content, fallback=None, context="podcast_episode_generation")
    if not isinstance(parsed, dict):
        raise ToolError("Podcast script generation did not return a JSON object.", tool_name=_TOOL_NAME)
    return _script_response_payload(
        parsed,
        title_override=title,
        script_model=effective_script_model,
        voice_a_id=voice_a_id,
        voice_b_id=voice_b_id,
    )


async def _synthesize_segments(
    content: dict[str, Any],
    *,
    execution_plan: _XAITTSExecutionPlan,
    language: str,
    tenant_id: str,
    usage_context: LLMUsageContext,
    usage_event_key_prefix: str,
) -> list[bytes]:
    segments = content["script"]
    if not isinstance(segments, list) or len(segments) > _MAX_SCRIPT_SEGMENTS:
        raise ToolError(
            f"Podcast script has too many speaker turns (max {_MAX_SCRIPT_SEGMENTS}).",
            tool_name=_TOOL_NAME,
        )

    async with httpx.AsyncClient(timeout=_TTS_HTTP_TIMEOUT) as client:

        async def _run_segment(index: int, segment: dict[str, Any]) -> bytes:
            async with _tts_semaphore:
                # xAI TTS does not return a durable request id. The UUID identifies this
                # actual paid dispatch so a later retry cannot collide with it.
                usage_event_key = f"{usage_event_key_prefix}:segment:{index}:{uuid.uuid4().hex}"
                return await _synthesize_segment(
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
                    tool_name=_TOOL_NAME,
                    is_retryable=True,
                )

            return [task.result() for task in tasks]
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 — cancel sibling TTS tasks before surfacing provider errors
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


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
    name=_TOOL_NAME,
    label="Create Podcast Episode",
    description=(
        "Create a durable podcast episode artifact with generated MP3 audio and a transcript, then return its ID. "
        "Use for short briefing, explainer, recap, or narrative audio up to 10 minutes."
    ),
    tags=["artifact", "audio", "podcast", "tts"],
    group="Agent Capabilities",
    icon="waveform-lines",
    timeout=900,
)
async def create_podcast_episode(
    brief: str,
    source_context: str | None = None,
    title: str | None = None,
    duration_minutes: PodcastDurationMinutes = 3.0,
    style_instruction: str | None = None,
    script_model: SupportedModelId | None = None,
    voice_a_id: XAITTSVoiceId | None = None,
    voice_b_id: XAITTSVoiceId | None = None,
    language: LanguageCode = _DEFAULT_LANGUAGE,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Create a podcast episode artifact.

    Args:
        brief: What the podcast episode should explain or summarize.
        source_context: Optional source material to ground the script.
        title: Optional episode title.
        duration_minutes: Target duration, between 2 and 10 minutes.
        style_instruction: Optional tone or format direction.
        script_model: Optional supported model id for script writing. Defaults
            to xai/grok-4.3 and may be remapped by tenant policy only when omitted.
        voice_a_id: Host A xAI voice id; built-in enum values or an 8-character custom id.
        voice_b_id: Host B xAI voice id; built-in enum values or an 8-character custom id.
        language: BCP-47 language code for xAI TTS.
    """
    if not isinstance(brief, str) or not brief.strip():
        raise ToolError("brief is required.", tool_name=_TOOL_NAME)

    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    if not conversation_id or not message_id:
        raise ToolError(f"{_TOOL_NAME} requires conversation_id and message_id.", tool_name=_TOOL_NAME)

    tenant = get_tenant_id()
    if not tenant:
        raise ToolError("Tenant context is required to create podcast episodes.", tool_name=_TOOL_NAME)

    explicit_script_model = script_model is not None
    if explicit_script_model and (
        not isinstance(script_model, str) or not script_model or script_model != script_model.strip()
    ):
        raise ToolError(
            "script_model must be a supported model id without surrounding whitespace.", tool_name=_TOOL_NAME
        )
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
    language_code = _language_code(language)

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
            **require_artifact_progress_state(
                _ARTIFACT_TYPE,
                index=0,
                progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
                owner_label=_TOOL_NAME,
            ),
        },
        validate_content=False,
    )
    artifact_id = artifact.id

    try:
        yield require_artifact_progress_payload(
            artifact_id,
            _ARTIFACT_TYPE,
            index=0,
            progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
            owner_label=_TOOL_NAME,
        )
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
        )
        scripted_artifact = await ArtifactService.update_artifact_content(artifact_id, content, message_id)
        if scripted_artifact is None:
            raise RuntimeError(f"Artifact {artifact_id} disappeared before its script was saved")
        content_before_audio = dict(content)

        yield await advance_artifact_progress(
            artifact_id,
            _ARTIFACT_TYPE,
            1,
            progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
            owner_label=_TOOL_NAME,
        )
        execution_plan = await _resolve_xai_tts_execution_plan(tenant)
        usage_context = LLMUsageContext(
            agent_id=runtime.identity.agent_id,
            conversation_id=conversation_id,
            call_id=runtime.execution.call_id,
            parent_call_id=runtime.execution.parent_call_id,
            root_call_id=runtime.execution.root_call_id,
        )
        chunks = await _synthesize_segments(
            content,
            execution_plan=execution_plan,
            language=language_code,
            tenant_id=tenant,
            usage_context=usage_context,
            usage_event_key_prefix=f"xai_tts:{artifact_id}:{runtime.execution.call_id}",
        )

        yield await advance_artifact_progress(
            artifact_id,
            _ARTIFACT_TYPE,
            2,
            progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
            owner_label=_TOOL_NAME,
        )
        audio_bytes, duration_seconds = await asyncio.to_thread(_stitch_mp3_segments, chunks)

        yield await advance_artifact_progress(
            artifact_id,
            _ARTIFACT_TYPE,
            3,
            progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
            owner_label=_TOOL_NAME,
        )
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

        audio_content_delta = {
            "audio_file_id": result["file_id"],
            "audio_filename": result["name"],
            "audio_content_type": result["content_type"],
            "duration_seconds": duration_seconds,
            "size_bytes": result["size"],
        }
        content = {**content, **audio_content_delta}
        merged_artifact = await ArtifactService.merge_artifact_content(
            artifact_id,
            audio_content_delta,
            message_id,
            base_content=content_before_audio,
        )
        if merged_artifact is None:
            raise RuntimeError(f"Artifact {artifact_id} disappeared before audio was saved")
        yield await advance_artifact_progress(
            artifact_id,
            _ARTIFACT_TYPE,
            4,
            progress_updates=_PODCAST_EPISODE_PROGRESS_UPDATES,
            owner_label=_TOOL_NAME,
        )
        completed_artifact = await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
        )
        if completed_artifact is None:
            raise RuntimeError(f"Artifact {artifact_id} disappeared while marking it complete")
    except (asyncio.CancelledError, GeneratorExit):
        await mark_artifact_cancelled(artifact_id)
        raise
    except Exception as exc:
        safe_error = redact_text(str(exc))
        logger.warning(
            "Podcast episode creation failed",
            event="podcast_episode.creation_failed",
            data={"artifact_id": artifact_id, "error": safe_error},
        )
        try:
            await ArtifactService.update_artifact_state(
                artifact_id,
                {"stream_status": "error", "status_label": "Podcast generation failed"},
            )
        except Exception as cleanup_error:  # noqa: BLE001 - preserve the creation failure
            logger.warning(
                "Failed to mark incomplete podcast artifact as errored",
                event="podcast_episode.cleanup_failed",
                data={"artifact_id": artifact_id, "error": redact_text(str(cleanup_error))},
            )
        raise

    yield {
        "type": "podcast_episode_result",
        "artifact_ids": [artifact_id],
        "title": content["title"],
        "audio_file_id": content["audio_file_id"],
        "duration_seconds": content["duration_seconds"],
    }
