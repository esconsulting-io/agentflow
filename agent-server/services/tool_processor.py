import asyncio
import json
import logging
from typing import Dict, Any

from tools import mcp
from error_handling import AgentError, RetryStrategy
from .openai_utils import extract_tool_result, validate_tool_arguments, create_pydantic_model_from_schema # Use relative import

logger = logging.getLogger(__name__)

# Constants for tool processing
MAX_TOOL_RETRIES = 3
TOOL_CALL_TIMEOUT = 30  # seconds

# Initialize retry strategy specifically for tool processing
retry_strategy = RetryStrategy()

async def process_tool_call(tool_call: Any, tool_args: Dict[str, Any], timeout: int = TOOL_CALL_TIMEOUT) -> Dict[str, Any]:
    """Process a single tool call with validation, execution, retry, and timeout."""
    if not hasattr(tool_call, 'function') or not tool_call.function.name:
        error_msg = "Tool call received with missing function or name"
        logger.error(f"{error_msg}: {tool_call}")
        raise ValueError(error_msg)
        
    tool_name = tool_call.function.name
    logger.info(f"Processing tool call: {tool_name} with args: {tool_args}")
    
    # 1. Get Schema (Best effort)
    tool_schema = None
    try:
        # Potential Optimization: Cache this list_tools() call if tools rarely change
        tools = await mcp.list_tools()
        tool_schema = next((tool["inputSchema"] for tool in tools if tool["name"] == tool_name), None)
    except Exception as e:
        logger.warning(f"Could not retrieve tool schema for {tool_name}: {e}")
    
    # 2. Validate Arguments (if schema available)
    validated_args = tool_args # Use original args if validation fails or schema missing
    if tool_schema:
        try:
            validated_args = validate_tool_arguments(tool_name, tool_args, tool_schema)
        except ValueError as e:
            logger.error(f"Tool argument validation failed for {tool_name}: {e}. Attempting to proceed with original arguments.")
            # Decide if we should raise or proceed with unvalidated args
            # For now, let's raise to be strict, but could yield an error chunk instead
            raise  # Re-raise the validation error
    else:
        logger.warning(f"No schema found for tool {tool_name}. Proceeding without argument validation.")

    # 3. Execute with Retry and Timeout
    retry_count = 0
    last_exception = None
    while retry_count < MAX_TOOL_RETRIES:
        try:
            task = asyncio.create_task(mcp.call_tool(tool_name, validated_args))
            result = await asyncio.wait_for(task, timeout=timeout)
            result_text = extract_tool_result(result)
            logger.debug(f"Tool {tool_name} result: {result_text[:200]}...") # Log truncated result
            
            retry_strategy.reset() # Reset retry strategy on success
            
            return {
                "tool": tool_name,
                "result": result_text,
                "id": tool_call.id,
                # Return the original arguments string as received from OpenAI
                "arguments": tool_call.function.arguments 
            }
        except asyncio.TimeoutError:
            last_exception = TimeoutError(f"Tool call to {tool_name} timed out after {timeout} seconds")
            logger.error(str(last_exception))
        except Exception as e:
            last_exception = e
            error = AgentError.from_pydantic_ai_error(e) # Attempt to classify error
            
            if not retry_strategy.should_retry(error):
                logger.error(f"Non-retryable error executing tool {tool_name}: {e}")
                raise last_exception # Re-raise the original exception
            
            retry_strategy.record_error(error)
            delay = retry_strategy.get_next_delay()
            logger.warning(f"Retrying tool {tool_name} after {delay:.2f}s (attempt {retry_count + 1}/{MAX_TOOL_RETRIES}). Error: {e}")
            await asyncio.sleep(delay)
            
        retry_count += 1

    # If loop finishes without returning, max retries were exceeded
    logger.error(f"Maximum retries ({MAX_TOOL_RETRIES}) exceeded for tool {tool_name}")
    raise last_exception or Exception(f"Tool {tool_name} failed after {MAX_TOOL_RETRIES} retries.") 