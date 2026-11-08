"""Tools for creating sandboxed HTML canvas artifacts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from artifacts.html_canvas.progress import HTML_CANVAS_PROGRESS_UPDATES as _HTML_CANVAS_PROGRESS_UPDATES
from artifacts.motion_html_canvas.progress import (
    MOTION_HTML_CANVAS_PROGRESS_UPDATES as _MOTION_HTML_CANVAS_PROGRESS_UPDATES,
)
from config.settings import DEFAULT_TOOL_LLM_CONFIG, DEFAULT_TOOL_MAX_TOKENS, LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import ToolRuntimeContext, tool
from framework.artifacts import ProgressPhrase
from framework.artifacts.html_charts import HTML_CHART_GUIDANCE
from framework.artifacts.html_safety import HtmlValidationError, HtmlValidationResult, validate_html_canvas_document
from framework.artifacts.progress import (
    advance_artifact_progress,
    mark_artifact_cancelled,
    require_artifact_progress_payload,
    require_artifact_progress_state,
    truncate_artifact_text,
    validate_artifact_text_limit,
)
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.brand_profile_service import get_artifact_brand_guidance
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
    "HTML must be self-contained: no script, noscript, iframe, form, object/embed tags, inline event handlers, "
    "navigation links, external images/resources (including SVG animation of href), CSS url() other than data: "
    "images, image-set(), or @import; inline CSS and Google Fonts links only."
)
_HTML_RESUBMIT_INSTRUCTION = "Fix the HTML and resubmit it in the html parameter."
_FRONTEND_DESIGN_GUIDANCE = (
    Path(__file__).with_name("html_canvas_design").joinpath("SKILL.md").read_text(encoding="utf-8")
)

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


def _validate_supplied_html(html: str, *, require_motion: bool, tool_name: str) -> HtmlValidationResult:
    try:
        return validate_html_canvas_document(html, require_motion=require_motion)
    except HtmlValidationError as error:
        raise _html_contract_tool_error(str(error), tool_name=tool_name) from None


def _base_llm_config() -> dict[str, Any]:
    return {**DEFAULT_TOOL_LLM_CONFIG, "max_tokens": DEFAULT_TOOL_MAX_TOKENS}


async def _llm_json(
    *,
    prompt: str,
    response_format: dict[str, Any],
    tool_name: str,
) -> dict[str, Any]:
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    llm_config = _base_llm_config()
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
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(params.model),
        tenant_id=get_tenant_id(),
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
    return f"""Create a polished, self-contained HTML document for an AgentFlow artifact.

Return strict JSON with:
- title: short artifact title
- html: complete HTML document
- source_summary: one sentence about the supplied source/data, or an empty string; never describe generation or repairs

Design guidance (Anthropic frontend-design; apply within the host contract below):
{_FRONTEND_DESIGN_GUIDANCE}

Host contract (takes precedence over general design guidance):
- This is a single generation call. Plan and critique internally; return only the required JSON.
  Do not ask follow-up questions, claim to have taken screenshots, or invent facts to complete the design.
- The user's brief and style hint own the visual direction. No mandatory layout, component kit, or palette.
- Use inline CSS and optional Google Fonts stylesheet links only.
- Do not include any <script>, <noscript>, iframe, form, object, embed, external images, remote CSS url(),
  image-set(), @import, inline event handlers, or navigation links.
- Prefer CSS, SVG, gradients, layout, typography, and data-shaped visual treatments.
- This is a responsive document, not a fixed-size slide. Its inline viewport is typically 320-800 CSS px
  wide and 320-560 CSS px tall; expanded view can be wider. These are design targets, not fixed dimensions.
  Vertical scrolling is available. Do not lock the document to a viewport height or hide essential overflow.
- Reflow content to the available width. Base column count and typography on the space each item actually
  has, including long titles, currency values, and translated labels. Do not shrink the entire page to fit.
- Keep each numeric value together; never wrap between its digits to make a metric card fit. Give the value
  more space or move the card to another row. Do not print style instructions as visible metadata.
- Size SVGs responsively and reserve space inside their viewBox for complete axis and value labels.
  Avoid collisions between labels and marks. Use comparable units on a shared scale.
- Prefer normal HTML/CSS text flow for labels in simple comparisons. If using SVG text, budget the full label
  width before the plot and space for end values after it; align labels with text-anchor rather than guessing
  that they will fit. Show one scale per chart unless a second scale adds distinct information.
- Wide tables or diagrams may use a local scrollable region when necessary; keep surrounding text readable.
- Use accessible contrast and semantic HTML.
- Preserve supplied facts exactly; do not invent causes, trends, or health thresholds.
- This canvas cannot run scripts or use inputs/forms. Do not imitate unavailable filters,
  sliders, or data-changing controls with decorative labels; clearly describe any static alternative.

Native chart contract:
{HTML_CHART_GUIDANCE}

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
    return f"""Create a polished timed HTML frame deck for an AgentFlow motion canvas.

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
- Do not include <noscript>, iframes, forms, object/embed, external images, remote CSS url(), image-set(),
  @import, inline event handlers, or navigation links.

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
    validate_artifact_text_limit(_HTML_REPAIR_LIMIT, owner_label="html_canvas._HTML_REPAIR_LIMIT")
    truncated_invalid_html = truncate_artifact_text(invalid_html, _HTML_REPAIR_LIMIT)
    return f"""{original_prompt}

The previous HTML failed validation:
{error}

Repair the document. Keep the same artifact intent, remove the violation, and return the same strict JSON shape.

Previous invalid HTML:
{truncated_invalid_html}
"""


async def _materialize_html(
    *,
    artifact_type: str,
    tool_name: str,
    brief: str,
    source_context: str | None,
    style_hint: str | None,
    title: str | None,
    supplied: HtmlValidationResult | None,
    duration_seconds: int | None,
    aspect_ratio: str | None,
) -> dict[str, Any]:
    require_motion = artifact_type == _MOTION_HTML_CANVAS_TYPE
    cleaned_source = truncate_artifact_text(source_context, _SOURCE_CONTEXT_LIMIT)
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

    if supplied is not None:
        validation = supplied
        candidate: dict[str, Any] = {
            "title": title or ("Motion Canvas" if require_motion else "HTML Canvas"),
            "source_summary": cleaned_source[:240],
        }
    else:
        prompt += await get_artifact_brand_guidance()
        candidate = await _llm_json(prompt=prompt, response_format=response_format, tool_name=tool_name)
        candidate_html = str(candidate.get("html") or "")
        try:
            validation = validate_html_canvas_document(candidate_html, require_motion=require_motion)
        except HtmlValidationError as first_error:
            candidate = await _llm_json(
                prompt=_repair_prompt(original_prompt=prompt, invalid_html=candidate_html, error=str(first_error)),
                response_format=response_format,
                tool_name=tool_name,
            )
            try:
                validation = validate_html_canvas_document(
                    str(candidate.get("html") or ""), require_motion=require_motion
                )
            except HtmlValidationError as second_error:
                raise _html_contract_tool_error(str(second_error), tool_name=tool_name) from second_error

    final_title = str(title or candidate.get("title") or ("Motion Canvas" if require_motion else "HTML Canvas")).strip()
    source_summary = str(candidate.get("source_summary") or "").strip() or None

    if require_motion:
        content = {
            "title": final_title,
            "html": validation.html,
            "duration_seconds": validation.duration_seconds or duration_seconds or 30,
            "aspect_ratio": target_aspect_ratio,
            "frame_count": validation.frame_count,
            "source_summary": source_summary,
        }
        return content

    return {"title": final_title, "html": validation.html, "source_summary": source_summary}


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
    progress_updates: tuple[ProgressPhrase, ...],
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    if not conversation_id or not message_id:
        raise ToolError(
            f"{tool_name} requires conversation_id and message_id.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    is_motion = artifact_type == _MOTION_HTML_CANVAS_TYPE
    # Supplied HTML is validated before the artifact row exists so a rejected
    # document never leaves an errored artifact behind.
    supplied = (
        _validate_supplied_html(html, require_motion=is_motion, tool_name=tool_name)
        if isinstance(html, str) and html.strip()
        else None
    )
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
            **require_artifact_progress_state(
                artifact_type,
                index=0,
                progress_updates=progress_updates,
                owner_label=tool_name,
            ),
        },
        validate_content=False,
    )
    artifact_id = artifact.id

    try:
        yield require_artifact_progress_payload(
            artifact_id,
            artifact_type,
            index=0,
            progress_updates=progress_updates,
            owner_label=tool_name,
        )
        yield await advance_artifact_progress(
            artifact_id,
            artifact_type,
            1,
            progress_updates=progress_updates,
            owner_label=tool_name,
        )
        yield await advance_artifact_progress(
            artifact_id,
            artifact_type,
            2,
            progress_updates=progress_updates,
            owner_label=tool_name,
        )
        content = await _materialize_html(
            artifact_type=artifact_type,
            tool_name=tool_name,
            brief=brief,
            source_context=source_context,
            style_hint=style_hint,
            title=title,
            supplied=supplied,
            duration_seconds=duration_seconds,
            aspect_ratio=aspect_ratio,
        )
        yield await advance_artifact_progress(
            artifact_id,
            artifact_type,
            3,
            progress_updates=progress_updates,
            owner_label=tool_name,
        )
        merged_artifact = await ArtifactService.merge_artifact_content(
            artifact_id,
            content,
            message_id,
            base_content=initial_content,
        )
        if merged_artifact is None:
            raise RuntimeError(f"Artifact {artifact_id} disappeared before content was saved")
        yield await advance_artifact_progress(
            artifact_id,
            artifact_type,
            4,
            progress_updates=progress_updates,
            owner_label=tool_name,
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
            "HTML canvas creation failed",
            event="html_canvas.creation_failed",
            data={"artifact_id": artifact_id, "artifact_type": artifact_type, "error": safe_error},
        )
        try:
            await ArtifactService.update_artifact_state(
                artifact_id,
                {"stream_status": "error", "status_label": "Canvas generation failed"},
            )
        except Exception as cleanup_error:  # noqa: BLE001 - preserve the creation failure
            logger.warning(
                "Failed to mark incomplete HTML canvas artifact as errored",
                event="html_canvas.cleanup_failed",
                data={"artifact_id": artifact_id, "error": redact_text(str(cleanup_error))},
            )
        raise

    result = {
        "type": f"{artifact_type}_result",
        "artifact_ids": [artifact_id],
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
    name="create_html_canvas",
    label="Create HTML Canvas",
    description=(
        "Create a durable sandboxed HTML artifact and return its ID. "
        "Use for polished raw HTML visuals that do not need timed playback."
        " Scripts, inputs, forms, and event handlers are prohibited; do not use it for filters or scenario sliders."
        " This creates a new HTML document; it cannot instantiate a saved artifact type or A2MDX renderer. "
        "For a saved type, load its artifact spec and emit its runtime data using its exact catalog tag."
    ),
    tags=["artifact", "html", "canvas", "design"],
    group="Agent Capabilities",
    icon="code_bracket",
    timeout=600,
    required_artifacts=(_HTML_CANVAS_TYPE,),
    required_skills=("html-canvas",),
)
async def create_html_canvas(
    brief: str,
    source_context: str | None = None,
    style_hint: str | None = None,
    title: str | None = None,
    html: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Create a general-purpose HTML canvas artifact.

    This tool creates a new HTML document. It does not resolve or instantiate
    saved artifact types or A2MDX renderers; use their catalog specs and tags.

    Args:
        brief: What the HTML artifact should communicate.
        source_context: Optional compact data/notes to design from.
        style_hint: Optional visual direction.
        title: Optional artifact title.
        html: Optional complete HTML document to validate and save instead of generating one.
            Supplied HTML is validated as-is; when validation fails, fix the violation and resubmit html.
            Must contain no script/iframe/form tags or external resources; inline CSS and Google Fonts links only.
            Also exclude noscript/object/embed tags, inline event handlers, navigation links, CSS url() other than
            data: images, image-set(), and @import. The stored HTML is the validator's canonical serialization.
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
        progress_updates=_HTML_CANVAS_PROGRESS_UPDATES,
        runtime=runtime,
    ):
        yield item


@tool(
    name="create_motion_html_canvas",
    label="Create Motion Canvas",
    description=(
        "Create a durable timed HTML frame-deck artifact and return its ID. "
        "Use for short HTML video previews, animated explainers, and frame-based narratives."
    ),
    tags=["artifact", "html", "motion", "canvas", "design"],
    group="Agent Capabilities",
    icon="film",
    timeout=600,
    required_artifacts=(_MOTION_HTML_CANVAS_TYPE,),
    required_skills=("motion-html-canvas",),
)
async def create_motion_html_canvas(
    brief: str,
    duration_seconds: MotionDurationSeconds = 30,
    aspect_ratio: AspectRatio = "16:9",
    source_context: str | None = None,
    style_hint: str | None = None,
    title: str | None = None,
    html: str | None = None,
    *,
    runtime: ToolRuntimeContext,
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
            Also exclude noscript/object/embed tags, inline event handlers, navigation links, CSS url() other than
            data: images, image-set(), and @import. The stored HTML is the validator's canonical serialization.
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
        progress_updates=_MOTION_HTML_CANVAS_PROGRESS_UPDATES,
        runtime=runtime,
    ):
        yield item
