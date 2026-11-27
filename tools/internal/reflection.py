"""
Reflection capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
Performs single LLM call to assess adequacy and provide critique if needed.

The reflection judge composes a multi-message request: a system rubric, the
original user request (preserving images on vision turns when the reflection
model is vision-capable), and the agent's draft answer. On text-only turns —
or when the reflection model cannot see images — the original request is sent
as plain text.
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field

from config.settings import REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS
from framework import ToolRuntimeContext
from framework.agent_request_options import AGENT_REQUEST_MESSAGE_MAX_CHARS
from framework.citations.egress import expand_owned_citation_messages
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import (
    JsonSchemaModelId,
    supports_vision,
)
from framework.llm.reasoning import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import ReflectionCriteria, ReflectionResult
from framework.models.core_models import LLMParams
from framework.prompts.templates import (
    REFLECTION_ANSWER_TEMPLATE,
    REFLECTION_CONVERSATION_TEMPLATE,
    REFLECTION_USER_PREAMBLE,
    build_reflection_rubric,
)
from framework.prompts.utils import format_conversation_history
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import resolve_reflection_model
from framework.tools.tool import Tool
from framework.utils.serialization import safe_json_loads
from framework.vision.attachment_images import resolve_attachment_images
from framework.vision.content_parts import content_has_media, extract_text_from_content

logger = get_logger()

MAX_REFLECTION_RESPONSE_CHARS = AGENT_REQUEST_MESSAGE_MAX_CHARS
MAX_REFLECTION_QUERY_CHARS = AGENT_REQUEST_MESSAGE_MAX_CHARS

# A multimodal content-part list has no single char cap (image payloads are
# bounded separately by ``MAX_IMAGE_SIZE``). Bound the structural size so a
# pathological number of parts can't blow up the request; the text portion is
# still capped at ``MAX_REFLECTION_QUERY_CHARS``.
MAX_REFLECTION_QUERY_PARTS = 64
REFLECTION_JUDGE_MAX_TOKENS = 16384

ReflectionResponse = Annotated[str, Field(min_length=1, max_length=MAX_REFLECTION_RESPONSE_CHARS)]
# ``original_query`` is either a plain text query or a full multimodal
# content-part list (str | list[dict]). Each branch carries its schema-level
# bound — the string length and the list part-count — so the tool stays
# bounded-and-explicit; the tool body additionally caps the list's text
# portion (which the schema can't express) and rejects empty/text-less input.
ReflectionQuery = (
    Annotated[str, Field(min_length=1, max_length=MAX_REFLECTION_QUERY_CHARS)]
    | Annotated[list[dict[str, Any]], Field(min_length=1, max_length=MAX_REFLECTION_QUERY_PARTS)]
)


def _validate_original_query(original_query: ReflectionQuery) -> ReflectionQuery:
    """Validate and normalize the original user request.

    Accepts either a non-empty text string or a multimodal content-part list.
    Caps the text portion at ``MAX_REFLECTION_QUERY_CHARS`` and the number of
    parts at ``MAX_REFLECTION_QUERY_PARTS``. Returns the stripped string for
    text input, or the original list for multimodal input.
    """
    if isinstance(original_query, str):
        stripped = original_query.strip()
        if not stripped or len(stripped) > MAX_REFLECTION_QUERY_CHARS:
            raise ToolError(
                f"original_query must be a non-empty string no longer than {MAX_REFLECTION_QUERY_CHARS} characters.",
                tool_name="reflection",
            )
        return stripped

    if isinstance(original_query, list):
        if not original_query:
            raise ToolError("original_query content list must not be empty.", tool_name="reflection")
        if len(original_query) > MAX_REFLECTION_QUERY_PARTS:
            raise ToolError(
                f"original_query content list must not exceed {MAX_REFLECTION_QUERY_PARTS} parts.",
                tool_name="reflection",
            )
        if len(extract_text_from_content(original_query)) > MAX_REFLECTION_QUERY_CHARS:
            raise ToolError(
                f"original_query text portion must not exceed {MAX_REFLECTION_QUERY_CHARS} characters.",
                tool_name="reflection",
            )
        if not extract_text_from_content(original_query).strip() and not content_has_media(original_query):
            raise ToolError(
                "original_query content list must contain text or media parts.",
                tool_name="reflection",
            )
        return original_query

    raise ToolError(
        "original_query must be a string or a list of content parts.",
        tool_name="reflection",
    )


def _build_original_request_content(
    original_query: ReflectionQuery,
    *,
    reflection_model: str,
) -> tuple[Any, bool]:
    """Build the user-message content carrying the original request.

    Returns ``(content, send_media)`` where ``content`` is the list of content
    parts (preamble text + the original parts) when media is sent, or a plain
    string when sending text only. ``send_media`` is True only when the input
    actually contains media AND the reflection model is vision-capable — so
    text-only turns and text-only models never pay the vision cost and never
    break on a non-vision model.
    """
    has_media = content_has_media(original_query)
    model_can_see = supports_vision(reflection_model)

    if has_media and model_can_see:
        parts: list[dict[str, Any]] = [{"type": "text", "text": REFLECTION_USER_PREAMBLE}]
        parts.extend(part for part in original_query if isinstance(part, dict))
        return parts, True

    if has_media and not model_can_see:
        logger.info(
            "Reflection model is not vision-capable; evaluating vision turn against extracted text only",
            event="reflection.vision_fallback",
            data={"model": reflection_model},
        )

    query_text = extract_text_from_content(original_query)
    return f"{REFLECTION_USER_PREAMBLE}\n{query_text}", False


async def reflection(
    response: ReflectionResponse,
    original_query: ReflectionQuery,
    reflection_model: JsonSchemaModelId | None = None,
    reflection_criteria: ReflectionCriteria | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[ReflectionResult, None]:
    """
    Evaluate response quality for the current turn.

    Use this after drafting an answer to decide whether the response is ready
    to return or should be revised. The tool returns a structured
    `ReflectionResult` payload.

    Returns:
        - outcome: whether the response passed or failed the quality check
        - critique: concise feedback for revision (empty when passed)
    """
    if not isinstance(response, str) or not response.strip() or len(response.strip()) > MAX_REFLECTION_RESPONSE_CHARS:
        raise ToolError(
            f"response must be a non-empty string no longer than {MAX_REFLECTION_RESPONSE_CHARS} characters.",
            tool_name="reflection",
        )
    response = response.strip()
    original_query = _validate_original_query(original_query)

    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

    # The judge call sets only the model. Resolution enforces tenant enablement + strict-JSON-schema
    # capability: the agent's persisted judge is used when the tenant still
    # allows it, otherwise the tenant house default, the utility model tier, or
    # the cheapest enabled schema-capable chat model — never a disabled,
    # verdict-incapable, or arbitrarily expensive judge.
    tenant_id = get_tenant_id()
    resolved_model = await resolve_reflection_model(tenant_id, reflection_model)
    llm_config: dict[str, Any] = {"model": resolved_model}

    # Prepare conversation context. ``format_conversation_history`` applies the
    # single recency bound, so this is the only place the window is capped.
    conversation_history = await expand_owned_citation_messages(
        [dict(item) for item in runtime.conversation.history], surface="reflection_history"
    )
    conversation_text = format_conversation_history(conversation_history) if conversation_history else ""

    llm_config["response_format"] = strict_json_schema(
        "reflection_result",
        {"outcome": {"type": "string", "enum": ["passed", "failed"]}, "critique": {"type": "string"}},
        ["outcome", "critique"],
    )

    # Compose the reflection request as discrete messages: the rubric as a
    # system instruction, then the original user request (multimodal when the
    # turn has media and the reflection model can see images), then the
    # conversation context plus the draft answer to evaluate.
    if isinstance(original_query, list):
        # The turn's uploaded images are references; the judge sees the pixels (or the cannot-view note) too.
        [resolved_query] = await resolve_attachment_images(
            [{"role": "user", "content": original_query}], model=resolved_model
        )
        original_query = resolved_query["content"]
    request_content, send_media = _build_original_request_content(
        original_query, reflection_model=llm_config.get("model")
    )

    user_follow_up = ""
    if conversation_text:
        user_follow_up += REFLECTION_CONVERSATION_TEMPLATE.format(conversation_history_text=conversation_text)
    user_follow_up += REFLECTION_ANSWER_TEMPLATE.format(agent_answer=response)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": build_reflection_rubric(reflection_criteria)},
        {"role": "user", "content": request_content},
        {"role": "user", "content": user_follow_up},
    ]

    # Create LLM call params (no streaming — we need the full response before processing)
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=False)

    completion = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=False,
        max_tokens=REFLECTION_JUDGE_MAX_TOKENS,
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(params.model),
        tenant_id=tenant_id,
        require_vision_model=send_media,
        request_timeout=REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS,
    )

    reflection_content = ""
    if completion and completion.choices:
        reflection_content = completion.choices[0].message.content or ""

    # The strict JSON schema guarantees an ``{outcome, critique}``
    # object on a successful parse. When the judge instead emits unparseable or
    # mistyped output we have no trustworthy verdict. Return ``errored`` so the
    # caller can publish under the fail-open policy without conflating an
    # infrastructure failure with a passed quality check.
    reflection_data = safe_json_loads(reflection_content, context="reflection_response")
    try:
        result = ReflectionResult.model_validate(reflection_data)
        if result.outcome == "errored":
            raise ValueError("The judge cannot report the internal errored outcome")
    except ValueError:
        logger.warning(
            "Reflection judge errored; approving draft under the fail-open policy",
            event="reflection.errored",
            data={"model": resolved_model},
        )
        yield ReflectionResult(outcome="errored", critique="")
        return

    logger.info(
        "Reflection assessment complete",
        event="reflection.assessment",
        data={"outcome": result.outcome, "model": resolved_model},
    )

    yield result


_REFLECTION_TOOL: Tool | None = None


def get_reflection_tool() -> Tool:
    """Return the internal reflection executable without registering a catalog tool."""
    global _REFLECTION_TOOL
    if _REFLECTION_TOOL is None:
        _REFLECTION_TOOL = Tool(
            name="reflection",
            label="Evaluate Response",
            description=(
                "Evaluate whether a draft response passes for the user query and return critique when revision "
                "is needed."
            ),
            func=reflection,
            strict_runtime_contract=True,
            tags=["reflection", "evaluation"],
            group="Agent Capabilities",
            icon="magnifying_glass",
        )
    return _REFLECTION_TOOL
