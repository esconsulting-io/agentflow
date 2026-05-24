"""
Reflection capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
Performs single LLM call to assess adequacy and provide critique if needed.
"""

from collections.abc import AsyncGenerator
from typing import Annotated

from pydantic import Field

from config.settings import DEFAULT_REFLECTION_LLM_CONFIG, MAIN_AGENT_NAME
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import ReflectionResult
from framework.models.core_models import LLMParams
from framework.prompts.templates import REFLECTION_PROMPT
from framework.prompts.utils import format_conversation_history
from framework.services.service_registry import ServiceRegistry
from framework.utils.serialization import safe_json_loads

logger = get_logger()

MAX_REFLECTION_RESPONSE_CHARS = 24000
MAX_REFLECTION_QUERY_CHARS = 8000

ReflectionResponse = Annotated[str, Field(min_length=1, max_length=MAX_REFLECTION_RESPONSE_CHARS)]
ReflectionQuery = Annotated[str, Field(min_length=1, max_length=MAX_REFLECTION_QUERY_CHARS)]


@tool(
    agent=MAIN_AGENT_NAME,
    label="Evaluate Response",
    tags=["reflection", "evaluation"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    description=(
        "Evaluate whether a draft response is adequate for the user query and return critique when revision is needed."
    ),
)
async def reflection(
    response: ReflectionResponse,
    original_query: ReflectionQuery,
    conversation_history: list[dict] | None = None,
    **kwargs,
) -> AsyncGenerator[ReflectionResult, None]:
    """
    Evaluate response quality for the current turn.

    Use this after drafting an answer to decide whether the response is ready
    to return or should be revised. The tool returns a structured
    `ReflectionResult` payload.

    Returns:
        - adequate: whether the response is acceptable as-is
        - critique: concise feedback for revision (empty when adequate)
    """
    if not isinstance(response, str) or not response.strip() or len(response.strip()) > MAX_REFLECTION_RESPONSE_CHARS:
        raise ToolError(
            f"response must be a non-empty string no longer than {MAX_REFLECTION_RESPONSE_CHARS} characters.",
            tool_name="reflection",
        )
    response = response.strip()
    if (
        not isinstance(original_query, str)
        or not original_query.strip()
        or len(original_query.strip()) > MAX_REFLECTION_QUERY_CHARS
    ):
        raise ToolError(
            f"original_query must be a non-empty string no longer than {MAX_REFLECTION_QUERY_CHARS} characters.",
            tool_name="reflection",
        )
    original_query = original_query.strip()

    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

    # Use default reflection LLM config
    llm_config = DEFAULT_REFLECTION_LLM_CONFIG.copy()

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        conversation_text = format_conversation_history(conversation_history[-5:])

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(f"Applying LLM config override to reflection: {llm_config_override}")
        llm_config.update(llm_config_override)

    llm_config["response_format"] = strict_json_schema(
        "reflection_result",
        {"adequate": {"type": "boolean"}, "critique": {"type": "string"}},
        ["adequate", "critique"],
    )

    # Format the reflection prompt with actual content
    reflection_prompt = REFLECTION_PROMPT.format(
        original_user_query=original_query,
        conversation_history_text=conversation_text,
        agent_answer=response,
    )

    # Prepare LLM messages
    messages = [
        {"role": "user", "content": reflection_prompt},
    ]

    # Create LLM call params (no streaming — we need the full response before processing)
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=False)

    completion = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=False,
        reasoning_effort=kwargs.get("reasoning_effort"),
        tenant_id=get_tenant_id(),
        model_use_case="reflection",
    )

    reflection_content = ""
    if completion and completion.choices:
        reflection_content = completion.choices[0].message.content or ""

    # Parse reflection result — default to inadequate on parse failure so broken
    # reflection doesn't silently approve responses.
    fallback_result = {
        "adequate": False,
        "critique": "Reflection produced invalid output; treating as inadequate.",
    }

    reflection_data = safe_json_loads(reflection_content, fallback=fallback_result, context="reflection_response")
    if reflection_data is fallback_result:
        logger.warning(f"Reflection returned unparseable JSON, defaulting to inadequate: {reflection_content[:200]}")
    if not isinstance(reflection_data, dict):
        reflection_data = fallback_result

    is_adequate = reflection_data.get("adequate", False)
    critique = reflection_data.get("critique", "")
    if not isinstance(is_adequate, bool) or not isinstance(critique, str):
        reflection_data = fallback_result
        is_adequate = reflection_data["adequate"]
        critique = reflection_data["critique"]

    logger.info(
        f"Reflection assessment: adequate={is_adequate}, critique='{critique[:100] if critique else 'None'}...'"
    )

    # Create standardized result using Pydantic model
    result = ReflectionResult(adequate=is_adequate, critique=critique)

    yield result
