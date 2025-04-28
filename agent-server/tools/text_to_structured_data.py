import json
import logging
from typing import Dict, Any, Optional
from pydantic import BaseModel

# Import the master agent instance
from core import master_agent, llm_service_instance
from framework import tool

logger = logging.getLogger(__name__)

class StructuredDataInput(BaseModel):
    input_text: str
    description_of_fields_and_attributes: str

@tool(
    agent=master_agent,
    name="convert_text_to_structured_data",
    description="Analyzes text and converts it to structured JSON data based on specified fields and attributes.",
    tags=["text", "conversion", "json", "data", "extraction", "structured"],
    group="Data Processing"
)
async def convert_text_to_structured_data(
    input_text: str, 
    description_of_fields_and_attributes: str
) -> Dict[str, Any]:
    """
    Analyzes the input text and uses an LLM to convert it to a JSON structure. The attributes of the
    returned JSON data are determined from the input description. This is a valuable tool to create
    data objects that may be needed by the user or another tool. Use this call once per input user request.
    
    Args:
        input_text: The text from which data will be derived
        description_of_fields_and_attributes: User input of data to be extracted from the text block
        
    Returns:
        dict: Structured data extracted from the text in JSON format
        
    Example:
        >>> convert_text_to_structured_data("The weather was rainy with a high of 75", "Include a numeric temperature and one word description of the weather")
        {"temperature": 75, "weather": "rainy"}
    """
    if not llm_service_instance:
        raise ValueError("No LLM service found. This tool cannot be used.")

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
    
    logger.debug(f"Sending template to LLM for text-to-structured-data conversion")
    
    # Create messages list for the LLM
    messages = [
        {"role": "system", "content": "You are a precise data extraction assistant. Your responses must be valid JSON only."},
        {"role": "user", "content": template}
    ]
    
    # Use the LLM service to get the completion with JSON response format
    completion = await llm_service_instance.create_completion(
        messages=messages,
        model="gpt-4o-mini",
        temperature=0.0  # Low temperature for consistent, deterministic output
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
    logger.debug(f"Successfully converted text to structured data")
    return structured_data 