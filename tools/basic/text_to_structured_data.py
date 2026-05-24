import json
from json import JSONDecodeError
import logging
from typing import Annotated, Any

from pydantic import Field

from config.settings import DEFAULT_TOOL_LLM_CONFIG, MAIN_AGENT_NAME
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.services.service_registry import ServiceRegistry

logger = logging.getLogger(__name__)

MAX_STRUCTURED_INPUT_CHARS = 20000
MAX_STRUCTURED_DESCRIPTION_CHARS = 2000

StructuredInputText = Annotated[str, Field(min_length=1, max_length=MAX_STRUCTURED_INPUT_CHARS)]
StructuredFieldDescription = Annotated[str, Field(min_length=1, max_length=MAX_STRUCTURED_DESCRIPTION_CHARS)]


@tool(
    agent=MAIN_AGENT_NAME,
    icon="table",
    name="convert_text_to_structured_data",
    label="Convert Text to Structured Data",
    description="Analyzes text and converts it to structured JSON data based on specified fields and attributes.",
    tags=["text", "conversion", "json", "data", "extraction", "structured"],
    group="Data Processing",
)
async def convert_text_to_structured_data(
    input_text: StructuredInputText,
    description_of_fields_and_attributes: StructuredFieldDescription,
    **kwargs,  # Hidden parameters for framework use (model, temperature, etc.)
) -> dict[str, Any]:
    """
    Analyzes the input text and uses an LLM to convert it to a JSON structure. The attributes of the
    returned JSON data are determined from the input description. This is a valuable tool to create
    data objects that may be needed by the user or another tool.

    Args:
        input_text: The text from which data will be derived
        description_of_fields_and_attributes: User input of data to be extracted from the text block
        **kwargs: Hidden parameters like model, temperature (uses centralized defaults from settings)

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

    # Use centralized tool LLM defaults, allow hidden overrides via kwargs.
    # Treat explicit None/empty-string overrides as "use default" so callers
    # that pass through framework kwargs without a real value don't bypass the
    # centralized config. Temperature uses None-only because 0.0 is a valid override.
    model_override = kwargs.get("model")
    target_model = model_override if model_override else DEFAULT_TOOL_LLM_CONFIG["model"]
    temperature_override = kwargs.get("temperature")
    target_temperature = (
        temperature_override if temperature_override is not None else DEFAULT_TOOL_LLM_CONFIG["temperature"]
    )
    max_tokens_override = kwargs.get("max_tokens")
    target_max_tokens = max_tokens_override if max_tokens_override else DEFAULT_TOOL_LLM_CONFIG["max_tokens"]

    completion = await llm_service.create_chat_completion(
        messages=messages,
        model=target_model,
        temperature=target_temperature,
        max_tokens=target_max_tokens,
        response_format={"type": "json_object"},
        stream=False,
        tenant_id=get_tenant_id(),
        model_use_case="tool",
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
