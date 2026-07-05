"""Tools for creating sandboxed HTML canvas artifacts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from config.settings import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_AGENT_MAX_TOKENS, LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import tool
from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from framework.artifacts.progress import artifact_progress_payload, artifact_progress_state
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.utils.serialization import safe_json_loads

logger = get_logger()

AspectRatio = Literal["16:9", "1:1", "9:16"]
MotionDurationSeconds = Annotated[int, Field(ge=1, le=600, description="Target motion playback duration in seconds.")]

_HTML_CANVAS_TYPE = "html_canvas"
_MOTION_HTML_CANVAS_TYPE = "motion_html_canvas"
_SOURCE_CONTEXT_LIMIT = 12000
_HTML_REPAIR_LIMIT = 50000
_DEFAULT_ASPECT_RATIO: AspectRatio = "16:9"
_ALLOWED_ASPECT_RATIOS = {"16:9", "1:1", "9:16"}
_HTML_SANDBOX_CONTRACT = (
    "HTML must be self-contained: no script, iframe, form, object/embed tags, inline event handlers, "
    "navigation links, external images/resources, CSS url(), or @import; inline CSS and Google Fonts links only."
)
_HTML_RESUBMIT_INSTRUCTION = "Fix the HTML and resubmit it in the html parameter."

_HTML_CANVAS_SCHEMA = strict_json_schema(
    "html_canvas_result",
    {
        "title": {"type": "string"},
        "html": {"type": "string"},
        "source_summary": {"type": "string"},
    },
    ["title", "html", "source_summary"],
)

_MOTION_HTML_CANVAS_SCHEMA = strict_json_schema(
    "motion_html_canvas_result",
    {
        "title": {"type": "string"},
        "html": {"type": "string"},
        "source_summary": {"type": "string"},
    },
    ["title", "html", "source_summary"],
)


def _progress_state(
    artifact_type: str,
    index: int,
    fallback_phase: str,
    fallback_status: str,
) -> dict[str, str]:
    state = artifact_progress_state(artifact_type, index=index)
    if state:
        return state
    return {
        "progress_phase": fallback_phase,
        "status_label": fallback_status,
    }


def _progress_payload(
    artifact_id: str,
    artifact_type: str,
    index: int,
    fallback_phase: str,
    fallback_status: str,
    **extra: Any,
) -> dict[str, Any]:
    payload = artifact_progress_payload(artifact_id, artifact_type, index=index)
    if payload:
        payload.update(extra)
        return payload
    return {
        "type": "artifact_progress",
        "artifact_id": artifact_id,
        "artifact_type": artifact_type,
        "phase": fallback_phase,
        "status": fallback_status,
        "status_label": fallback_status,
        **extra,
    }


async def _advance_progress(
    artifact_id: str,
    artifact_type: str,
    index: int,
    fallback_phase: str,
    fallback_status: str,
    **extra: Any,
) -> dict[str, Any]:
    state_update = {
        "stream_status": "executing",
        **_progress_state(artifact_type, index, fallback_phase, fallback_status),
    }
    await ArtifactService.update_artifact_state(artifact_id, state_update)
    return _progress_payload(artifact_id, artifact_type, index, fallback_phase, fallback_status, **extra)


async def _mark_cancelled(artifact_id: str) -> None:
    await ArtifactService.update_artifact_state(
        artifact_id,
        {"stream_status": "cancelled", "status_label": "Cancelled", "progress_phase": None},
    )


def _truncate(value: str | None, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[truncated]"


def _require_brief(brief: str, *, tool_name: str) -> str:
    if not isinstance(brief, str) or not brief.strip():
        raise ToolError("brief is required.", tool_name=tool_name)
    return brief.strip()


def _require_aspect_ratio(value: str | None, *, tool_name: str) -> AspectRatio:
    if value is None:
        return _DEFAULT_ASPECT_RATIO
    if isinstance(value, str) and value in _ALLOWED_ASPECT_RATIOS:
        return cast(AspectRatio, value)
    raise ToolError("aspect_ratio must be one of: 16:9, 1:1, 9:16.", tool_name=tool_name)


def _html_contract_tool_error(
    violation: str,
    *,
    tool_name: str,
) -> ToolError:
    return ToolError(
        f"HTML canvas validation failed: {violation} {_HTML_SANDBOX_CONTRACT} {_HTML_RESUBMIT_INSTRUCTION}",
        tool_name=tool_name,
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )


def _base_llm_config(**kwargs: Any) -> dict[str, Any]:
    llm_config = {**DEFAULT_AGENT_LLM_CONFIG, "max_tokens": DEFAULT_AGENT_MAX_TOKENS}
    context = kwargs.get("_context") or {}
    override = context.get("llm_config_override")
    if override:
        llm_config.update(override)
    if kwargs.get("model"):
        llm_config["model"] = kwargs["model"]
    if kwargs.get("temperature") is not None:
        llm_config["temperature"] = kwargs["temperature"]
    if kwargs.get("max_tokens") is not None:
        llm_config["max_tokens"] = kwargs["max_tokens"]
    return llm_config


async def _llm_json(
    *,
    prompt: str,
    response_format: dict[str, Any],
    kwargs: dict[str, Any],
    tool_name: str,
) -> dict[str, Any]:
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    llm_config = _base_llm_config(**kwargs)
    llm_config["response_format"] = response_format
    messages = [{"role": "user", "content": prompt}]
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=False)
    completion = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        max_tokens=llm_config.get("max_tokens"),
        response_format=params.response_format,
        stream=False,
        reasoning_effort=kwargs.get("reasoning_effort"),
        tenant_id=get_tenant_id(),
        model_use_case="tool",
        request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
    )
    content = completion.choices[0].message.content if completion and completion.choices else ""
    parsed = safe_json_loads(content, fallback=None, context="html_canvas_generation")
    if not isinstance(parsed, dict):
        raise ToolError(
            "HTML canvas generation failed: expected a JSON object with title, html, and source_summary. "
            f"{_HTML_SANDBOX_CONTRACT} {_HTML_RESUBMIT_INSTRUCTION}",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return parsed


def _html_canvas_prompt(*, brief: str, source_context: str, style_hint: str | None) -> str:
    style = f"\nStyle hint: {style_hint.strip()}" if isinstance(style_hint, str) and style_hint.strip() else ""
    return f"""Create a polished, self-contained HTML document for a Syncly chat artifact.

Return strict JSON with:
- title: short artifact title
- html: complete HTML document
- source_summary: one-sentence summary of the source/context, or an empty string

Design requirements:
- Make it visually appealing and specific to the brief, not generic.
- If the style hint names a template or visual system, preserve its palette, typography, spacing rhythm,
  density, and decorative vocabulary unless doing so would violate this contract.
- Use inline CSS and optional Google Fonts stylesheet links only.
- Do not include any <script>, iframe, form, object, embed, external images, remote CSS url(), @import,
  inline event handlers, or navigation links.
- Prefer CSS, SVG, gradients, layout, typography, and data-shaped visual treatments.
- Fit in a bounded iframe without requiring tiny text or horizontal overflow.
- Use accessible contrast and semantic HTML.
- Avoid one-note purple/blue gradients, generic centered hero layouts, and decorative clutter.

Brief:
{brief.strip()}{style}

Source context:
{source_context or "(none)"}
"""


def _motion_prompt(
    *,
    brief: str,
    source_context: str,
    style_hint: str | None,
    duration_seconds: int,
    aspect_ratio: str,
) -> str:
    style = f"\nStyle hint: {style_hint.strip()}" if isinstance(style_hint, str) and style_hint.strip() else ""
    return f"""Create a polished timed HTML frame deck for a Syncly motion canvas.

Return strict JSON with:
- title: short artifact title
- html: complete HTML document
- source_summary: one-sentence summary of the source/context, or an empty string

Motion contract:
- No <script>. The host app injects playback runtime.
- Include exactly one root element with data-motion-canvas.
- Use one or more <section class="motion-frame" data-duration="SECONDS"> frames inside that root.
- Frame durations should sum to about {duration_seconds} seconds and must be positive.
- Use aspect ratio {aspect_ratio}; design for a fixed stage that scales responsively.
- Style frames so [data-active="true"] is visible and inactive frames are hidden or visually inert.
- Use only inline CSS and optional Google Fonts stylesheet links.
- Do not include iframes, forms, object/embed, external images, remote CSS url(), @import, inline event
  handlers, or navigation links.

Design requirements:
- Treat this like short editorial motion graphics, not a webpage.
- If the style hint names a template or visual system, preserve its palette, typography, spacing rhythm,
  density, and decorative vocabulary unless doing so would violate this contract.
- Use big readable typography, strong layout, SVG/data visuals when useful, and 2-8 purposeful frames.
- Avoid content cram: split ideas across frames and drop low-value detail.
- Avoid generic AI aesthetics, purple gradients on white, and repeated card grids.
- Include prefers-reduced-motion handling.

Brief:
{brief.strip()}{style}

Source context:
{source_context or "(none)"}
"""


def _repair_prompt(
    *,
    original_prompt: str,
    invalid_html: str,
    error: str,
) -> str:
    return f"""{original_prompt}

The previous HTML failed validation:
{error}

Repair the document. Keep the same artifact intent, remove the violation, and return the same strict JSON shape.

Previous invalid HTML:
{_truncate(invalid_html, _HTML_REPAIR_LIMIT)}
"""


async def _materialize_html(
    *,
    artifact_type: str,
    tool_name: str,
    brief: str,
    source_context: str | None,
    style_hint: str | None,
    title: str | None,
    html: str | None,
    duration_seconds: int | None,
    aspect_ratio: str | None,
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any], int | None]:
    require_motion = artifact_type == _MOTION_HTML_CANVAS_TYPE
    cleaned_source = _truncate(source_context, _SOURCE_CONTEXT_LIMIT)
    target_aspect_ratio = (
        _require_aspect_ratio(aspect_ratio, tool_name=tool_name) if require_motion else _DEFAULT_ASPECT_RATIO
    )
    response_format = _MOTION_HTML_CANVAS_SCHEMA if require_motion else _HTML_CANVAS_SCHEMA
    prompt = (
        _motion_prompt(
            brief=brief,
            source_context=cleaned_source,
            style_hint=style_hint,
            duration_seconds=duration_seconds or 30,
            aspect_ratio=target_aspect_ratio,
        )
        if require_motion
        else _html_canvas_prompt(brief=brief, source_context=cleaned_source, style_hint=style_hint)
    )

    supplied_html = bool(isinstance(html, str) and html.strip())
    if supplied_html:
        default_title = "Motion Canvas" if require_motion else "HTML Canvas"
        candidate = {
            "title": title or default_title,
            "html": html,
            "source_summary": cleaned_source[:240],
        }
    else:
        candidate = await _llm_json(prompt=prompt, response_format=response_format, kwargs=kwargs, tool_name=tool_name)

    candidate_html = str(candidate.get("html") or "")
    try:
        validation = validate_html_canvas_document(candidate_html, require_motion=require_motion)
    except HtmlValidationError as first_error:
        if supplied_html:
            raise _html_contract_tool_error(str(first_error), tool_name=tool_name) from None
        repaired = await _llm_json(
            prompt=_repair_prompt(original_prompt=prompt, invalid_html=candidate_html, error=str(first_error)),
            response_format=response_format,
            kwargs=kwargs,
            tool_name=tool_name,
        )
        candidate = repaired
        candidate_html = str(candidate.get("html") or "")
        try:
            validation = validate_html_canvas_document(candidate_html, require_motion=require_motion)
        except HtmlValidationError as second_error:
            raise _html_contract_tool_error(str(second_error), tool_name=tool_name) from second_error

    final_title = str(title or candidate.get("title") or ("Motion Canvas" if require_motion else "HTML Canvas")).strip()
    source_summary = str(candidate.get("source_summary") or "").strip() or None

    if require_motion:
        content = {
            "title": final_title,
            "html": candidate_html,
            "duration_seconds": validation.duration_seconds or duration_seconds or 30,
            "aspect_ratio": target_aspect_ratio,
            "frame_count": validation.frame_count,
            "source_summary": source_summary,
        }
        return content, validation.frame_count

    return {"title": final_title, "html": candidate_html, "source_summary": source_summary}, None


async def _create_canvas_artifact(
    *,
    artifact_type: str,
    tool_name: str,
    brief: str,
    source_context: str | None,
    style_hint: str | None,
    title: str | None,
    html: str | None,
    duration_seconds: int | None,
    aspect_ratio: str | None,
    kwargs: dict[str, Any],
) -> AsyncGenerator[Any, None]:
    conversation_id = kwargs.get("conversation_id")
    message_id = kwargs.get("message_id")
    if not conversation_id or not message_id:
        raise ToolError(
            f"{tool_name} requires conversation_id and message_id.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    is_motion = artifact_type == _MOTION_HTML_CANVAS_TYPE
    initial_content: dict[str, Any] = {
        "title": title or ("Motion Canvas" if is_motion else "HTML Canvas"),
        "html": "",
        "source_summary": None,
    }
    if is_motion:
        initial_content.update(
            {
                "duration_seconds": duration_seconds or 30,
                "aspect_ratio": _require_aspect_ratio(aspect_ratio, tool_name=tool_name),
                "frame_count": 0,
            }
        )

    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=initial_content,
        created_by_part_id=message_id,
        state={
            "stream_status": "in_progress",
            **_progress_state(artifact_type, 0, "brief", "Starting the canvas..."),
        },
        validate_content=False,
    )
    artifact_id = artifact.id

    try:
        yield _progress_payload(artifact_id, artifact_type, 0, "brief", "Starting the canvas...")
        yield await _advance_progress(
            artifact_id,
            artifact_type,
            1,
            "composition",
            "Designing the canvas...",
        )
        yield await _advance_progress(
            artifact_id,
            artifact_type,
            2,
            "visuals" if not is_motion else "motion",
            "Balancing the visuals..." if not is_motion else "Tuning the motion...",
        )
        content, frame_count = await _materialize_html(
            artifact_type=artifact_type,
            tool_name=tool_name,
            brief=brief,
            source_context=source_context,
            style_hint=style_hint,
            title=title,
            html=html,
            duration_seconds=duration_seconds,
            aspect_ratio=aspect_ratio,
            kwargs=kwargs,
        )
        yield await _advance_progress(
            artifact_id,
            artifact_type,
            3,
            "validation",
            "Checking the HTML contract...",
        )
        await ArtifactService.merge_artifact_content(
            artifact_id,
            content,
            message_id,
            base_content=initial_content,
        )
        yield await _advance_progress(
            artifact_id,
            artifact_type,
            4,
            "polish",
            "Preparing the canvas...",
            **({"frame_count": frame_count} if frame_count is not None else {}),
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "complete", "status_label": None, "progress_phase": None},
        )
    except (asyncio.CancelledError, GeneratorExit):
        await _mark_cancelled(artifact_id)
        raise
    except Exception as exc:
        safe_error = redact_text(str(exc))
        logger.warning(
            "HTML canvas creation failed",
            event="html_canvas.creation_failed",
            data={"artifact_id": artifact_id, "artifact_type": artifact_type, "error": safe_error},
        )
        await ArtifactService.update_artifact_state(
            artifact_id,
            {"stream_status": "error", "status_label": safe_error[:160]},
        )
        raise

    result = {
        "type": f"{artifact_type}_result",
        "artifact_id": artifact_id,
        "artifact_type": artifact_type,
        "title": content.get("title"),
    }
    if is_motion:
        result.update(
            {
                "duration_seconds": content.get("duration_seconds"),
                "frame_count": content.get("frame_count"),
                "aspect_ratio": content.get("aspect_ratio"),
            }
        )
    yield result


@tool(
    agent=["MainAgent"],
    name="create_html_canvas",
    label="Create HTML Canvas",
    description=(
        "Create a durable sandboxed HTML artifact rendered inline in chat. "
        "Use for polished raw HTML visuals that do not need timed playback."
    ),
    tags=["artifact", "html", "canvas", "design"],
    group="Agent Capabilities",
    icon="code_bracket",
    timeout=600,
)
async def create_html_canvas(
    brief: str,
    source_context: str | None = None,
    style_hint: str | None = None,
    title: str | None = None,
    html: str | None = None,
    **kwargs: Any,
) -> AsyncGenerator[Any, None]:
    """
    Create a general-purpose HTML canvas artifact.

    Args:
        brief: What the HTML artifact should communicate.
        source_context: Optional compact data/notes to design from.
        style_hint: Optional visual direction.
        title: Optional artifact title.
        html: Optional complete HTML document to validate and save instead of generating one.
            Supplied HTML is validated as-is; when validation fails, fix the violation and resubmit html.
            Must contain no script/iframe/form tags or external resources; inline CSS and Google Fonts links only.
            Also exclude object/embed tags, inline event handlers, navigation links, CSS url(), and @import.
    """
    brief = _require_brief(brief, tool_name="create_html_canvas")
    async for item in _create_canvas_artifact(
        artifact_type=_HTML_CANVAS_TYPE,
        tool_name="create_html_canvas",
        brief=brief,
        source_context=source_context,
        style_hint=style_hint,
        title=title,
        html=html,
        duration_seconds=None,
        aspect_ratio=None,
        kwargs=kwargs,
    ):
        yield item


@tool(
    agent=["MainAgent"],
    name="create_motion_html_canvas",
    label="Create Motion Canvas",
    description=(
        "Create a durable timed HTML frame-deck artifact rendered inline in chat. "
        "Use for short HTML video previews, animated explainers, and frame-based narratives."
    ),
    tags=["artifact", "html", "motion", "canvas", "design"],
    group="Agent Capabilities",
    icon="film",
    timeout=600,
)
async def create_motion_html_canvas(
    brief: str,
    duration_seconds: MotionDurationSeconds = 30,
    aspect_ratio: AspectRatio = "16:9",
    source_context: str | None = None,
    style_hint: str | None = None,
    title: str | None = None,
    html: str | None = None,
    **kwargs: Any,
) -> AsyncGenerator[Any, None]:
    """
    Create a timed motion HTML canvas artifact.

    Args:
        brief: What the motion canvas should communicate.
        duration_seconds: Target duration, up to 600 seconds.
        aspect_ratio: Stage aspect ratio.
        source_context: Optional compact data/notes to design from.
        style_hint: Optional visual direction.
        title: Optional artifact title.
        html: Optional complete motion HTML document to validate and save instead of generating one.
            Supplied HTML is validated as-is; when validation fails, fix the violation and resubmit html.
            Must contain no script/iframe/form tags or external resources; inline CSS and Google Fonts links only.
            Also exclude object/embed tags, inline event handlers, navigation links, CSS url(), and @import.
    """
    brief = _require_brief(brief, tool_name="create_motion_html_canvas")
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int):
        raise ToolError("duration_seconds must be an integer between 1 and 600.", tool_name="create_motion_html_canvas")
    if duration_seconds < 1 or duration_seconds > 600:
        raise ToolError("duration_seconds must be between 1 and 600.", tool_name="create_motion_html_canvas")
    target_duration = duration_seconds
    target_aspect_ratio = _require_aspect_ratio(aspect_ratio, tool_name="create_motion_html_canvas")
    async for item in _create_canvas_artifact(
        artifact_type=_MOTION_HTML_CANVAS_TYPE,
        tool_name="create_motion_html_canvas",
        brief=brief,
        source_context=source_context,
        style_hint=style_hint,
        title=title,
        html=html,
        duration_seconds=target_duration,
        aspect_ratio=target_aspect_ratio,
        kwargs=kwargs,
    ):
        yield item
