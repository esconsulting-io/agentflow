import json
from json import JSONDecodeError
import logging
from typing import Annotated, Any

from pydantic import Field

from config.settings import DEFAULT_TOOL_LLM_CONFIG, DEFAULT_TOOL_MAX_TOKENS
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.services.service_registry import ServiceRegistry

logger = logging.getLogger(__name__)

MAX_STRUCTURED_INPUT_CHARS = 20000
MAX_STRUCTURED_DESCRIPTION_CHARS = 2000

StructuredInputText = Annotated[str, Field(min_length=1, max_length=MAX_STRUCTURED_INPUT_CHARS)]
StructuredFieldDescription = Annotated[str, Field(min_length=1, max_length=MAX_STRUCTURED_DESCRIPTION_CHARS)]


@tool(
    icon="table",
    name="convert_text_to_structured_data",
    label="Convert Text to Structured Data",
    description=(
        "Converts text into a JSON object with the fields you specify, using a separate model call on the full "
        "text you pass. Use it only when another tool or the user needs structured JSON output that must follow "
        "a field schema exactly. For simple extraction from text you already have (lists of names, emails, "
        "numbers), answer directly instead."
    ),
    tags=["text", "conversion", "json", "data", "extraction", "structured"],
    group="Data Processing",
)
async def convert_text_to_structured_data(
    input_text: StructuredInputText,
    description_of_fields_and_attributes: StructuredFieldDescription,
) -> dict[str, Any]:
    """
    Convert text to a JSON object shaped by a field description, with one extraction-model call.

    Args:
        input_text: The text from which data will be derived
        description_of_fields_and_attributes: User input of data to be extracted from the text block

    Returns:
        dict: Structured data extracted from the text in JSON format

    Example:
        # convert_text_to_structured_data(
        #     "The weather was rainy with a high of 75",
        #     "Include a numeric temperature and one word description of the weather"
        # )
        # Expected Output: {"temperature": 75, "weather": "rainy"}
    """
    input_text = _require_text(
        input_text,
        field_name="input_text",
        max_chars=MAX_STRUCTURED_INPUT_CHARS,
    )
    description_of_fields_and_attributes = _require_text(
        description_of_fields_and_attributes,
        field_name="description_of_fields_and_attributes",
        max_chars=MAX_STRUCTURED_DESCRIPTION_CHARS,
    )
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

    template = (
        "Extract a JSON object from the input text using this field description:\n"
        f"{description_of_fields_and_attributes}\n\n"
        "Return every requested field, using an empty string when a value is unavailable. "
        "Return only valid JSON without explanation.\n\n"
        "Input text:\n"
        f"{input_text}"
    )

    logger.debug("Sending template to LLM for text-to-structured-data conversion")

    # Create messages list for the LLM
    messages = [
        {
            "role": "system",
            "content": "You are a precise data extraction assistant. Your responses must be valid JSON only.",
        },
        {"role": "user", "content": template},
    ]

    completion = await llm_service.create_chat_completion(
        messages=messages,
        model=DEFAULT_TOOL_LLM_CONFIG["model"],
        temperature=DEFAULT_TOOL_LLM_CONFIG["temperature"],
        max_tokens=DEFAULT_TOOL_MAX_TOKENS,
        response_format={"type": "json_object"},
        stream=False,
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(DEFAULT_TOOL_LLM_CONFIG["model"]),
        tenant_id=get_tenant_id(),
    )

    # Extract the content from the completion
    content = completion.choices[0].message.content
    if not isinstance(content, str):
        raise ToolError(
            "The extraction model returned no JSON content. Retry with a simpler field description.",
            tool_name="convert_text_to_structured_data",
            is_retryable=True,
            error_type="INVALID_STRUCTURED_JSON",
        )

    # Parse the JSON content
    try:
        structured_data = json.loads(content)
    except JSONDecodeError as exc:
        raise ToolError(
            "The extraction model returned invalid JSON. Retry with a simpler field description.",
            tool_name="convert_text_to_structured_data",
            is_retryable=True,
            error_type="INVALID_STRUCTURED_JSON",
        ) from exc
    if not isinstance(structured_data, dict):
        raise ToolError(
            "The extraction model returned JSON that was not an object. Retry with object-shaped fields.",
            tool_name="convert_text_to_structured_data",
            is_retryable=True,
            error_type="INVALID_STRUCTURED_JSON",
        )
    logger.debug("Successfully converted text to structured data")
    return structured_data


def _require_text(value: Any, *, field_name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(
            f"{field_name} is required",
            tool_name="convert_text_to_structured_data",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(value) > max_chars:
        raise ToolError(
            f"{field_name} cannot exceed {max_chars} characters",
            tool_name="convert_text_to_structured_data",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return value
