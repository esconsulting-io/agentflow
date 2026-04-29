import json
import logging
from typing import Any

from config.settings import DEFAULT_TOOL_LLM_CONFIG, MAIN_AGENT_NAME
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.llm.llm_protocol import LLMService
from framework.services.service_registry import ServiceRegistry

logger = logging.getLogger(__name__)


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
    input_text: str,
    description_of_fields_and_attributes: str,
    **kwargs,  # Hidden parameters for framework use (model, temperature, etc.)
) -> dict[str, Any]:
    """
    Analyzes the input text and uses an LLM to convert it to a JSON structure. The attributes of the
    returned JSON data are determined from the input description. This is a valuable tool to create
    data objects that may be needed by the user or another tool. Use this call once per input user request.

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
    llm_service = ServiceRegistry.get("llm_service", LLMService)

    # Create template for extraction
    template = f"""
    You are an automated system that helps to extract content and data from
    the users inputed language. Review the user input text below and create a JSON object
    that {description_of_fields_and_attributes}.

    Be sure to return each column requested even if you have to leave it blank "".

    Make sure your response is ONLY valid JSON without any explanation.

    Input Text:
    {input_text}
    """

    logger.debug("Sending template to LLM for text-to-structured-data conversion")

    # Create messages list for the LLM
    messages = [
        {
            "role": "system",
            "content": "You are a precise data extraction assistant. Your responses must be valid JSON only.",
        },
        {"role": "user", "content": template},
    ]

    # Use centralized tool LLM defaults, allow hidden overrides via kwargs
    target_model = kwargs.get("model") or DEFAULT_TOOL_LLM_CONFIG["model"]
    target_temperature = kwargs.get("temperature", DEFAULT_TOOL_LLM_CONFIG["temperature"])
    target_max_tokens = kwargs.get("max_tokens", DEFAULT_TOOL_LLM_CONFIG["max_tokens"])

    completion = await llm_service.create_chat_completion(
        messages=messages,
        model=target_model,
        temperature=target_temperature,
        max_tokens=target_max_tokens,
        stream=False,
        tenant_id=get_tenant_id(),
        model_use_case="tool",
    )

    # Extract the content from the completion
    content = completion.choices[0].message.content

    # Clean up content to ensure it's valid JSON
    # Sometimes LLM might add backticks or explanation text
    content = content.strip()
    if content.startswith("```json"):
        content = content.replace("```json", "", 1).strip()
    if content.startswith("```"):
        content = content.replace("```", "", 1).strip()
    if content.endswith("```"):
        content = content.rsplit("```", 1)[0].strip()

    # Parse the JSON content
    structured_data = json.loads(content)
    logger.debug("Successfully converted text to structured data")
    return structured_data
