import os
import json
import logging
import asyncio
from typing import List, Dict, Any
import openai
from dotenv import load_dotenv
from tools import mcp
from error_handling import AgentError, RetryStrategy
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior, AgentRunError

# Configure logging
logger = logging.getLogger(__name__)

# Load environment variables and initialize client
load_dotenv()
client = openai.OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

# Initialize retry strategy
retry_strategy = RetryStrategy()

def convert_to_openai_messages(messages: List[Dict]) -> List[Dict]:
    """Convert rich history format to OpenAI format."""
    openai_messages = []
    for msg in messages:
        if msg.get("role") in ["user", "assistant", "tool"]:
            openai_msg = {
                "role": msg["role"],
                "content": msg["content"]
            }
            
            if msg.get("tool_calls"):
                openai_msg["tool_calls"] = msg["tool_calls"]
            
            if msg.get("tool_call_id"):
                openai_msg["tool_call_id"] = msg["tool_call_id"]
            
            openai_messages.append(openai_msg)
    return openai_messages

def extract_tool_result(result: Any) -> str:
    """Extract text content from tool result."""
    if isinstance(result, list) and len(result) > 0 and hasattr(result[0], 'text'):
        return result[0].text
    return str(result)

async def process_tool_call(tool_call: Any, tool_args: Dict[str, Any]) -> Dict[str, Any]:
    """Process a single tool call and return the result."""
    if not tool_call.function.name:
        error = AgentError(
            error_type="INVALID_TOOL_CALL",
            error_message="Tool call received with no tool name",
            context={"tool_call": tool_call},
            retryable=False,
            max_retries=0,
            retry_delay=0
        )
        logger.error(error.error_message)
        raise ValueError(error.error_message)
        
    tool_name = tool_call.function.name
    logger.info(f"Calling tool: {tool_name} with args: {tool_args}")
    
    while True:
        try:
            # Pass arguments directly to call_tool
            result = await mcp.call_tool(tool_name, tool_args)
            result_text = extract_tool_result(result)
            logger.debug(f"Tool result: {result_text}")
            
            # Reset retry strategy on success
            retry_strategy.reset()
            
            return {
                "tool": tool_name,
                "result": result_text,
                "id": tool_call.id,
                "arguments": tool_call.function.arguments
            }
        except Exception as e:
            error = AgentError.from_pydantic_ai_error(e)
            
            if not retry_strategy.should_retry(error):
                logger.error(f"Error executing tool {tool_name}: {e}")
                raise
            
            retry_strategy.record_error(error)
            delay = retry_strategy.get_next_delay()
            logger.warning(f"Retrying tool {tool_name} after {delay} seconds (attempt {retry_strategy.current_retry})")
            await asyncio.sleep(delay)

async def stream_response(messages: List[Dict], openai_tools: List[Dict]):
    """Stream responses from OpenAI, including tool calls and their results."""
    try:
        openai_messages = convert_to_openai_messages(messages)
        logger.debug(f"OpenAI messages: {openai_messages}")
        logger.debug(f"OpenAI tools: {openai_tools}")

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=openai_messages,
            tools=openai_tools,
            tool_choice="auto",
            stream=True
        )
        
        collected_content = ""
        current_tool_call = None
        accumulated_args = ""
        
        for chunk in response:
            if not chunk.choices[0].delta:
                continue
                
            delta = chunk.choices[0].delta
            logger.debug(f"Received delta: {delta}")
            
            if delta.content:
                collected_content += delta.content
                yield json.dumps({"type": "content", "content": delta.content}) + "\n"
            
            if delta.tool_calls:
                for tool_call in delta.tool_calls:
                    # Initialize or update current tool call
                    if tool_call.id:
                        if not current_tool_call or current_tool_call.id != tool_call.id:
                            current_tool_call = tool_call
                            accumulated_args = ""
                    
                    # Accumulate function arguments
                    if tool_call.function and tool_call.function.arguments:
                        accumulated_args += tool_call.function.arguments
                        
                        try:
                            # Check if we have complete JSON
                            if accumulated_args.strip().startswith("{") and accumulated_args.strip().endswith("}"):
                                tool_args = json.loads(accumulated_args)
                                
                                # Get tool name from the current tool call
                                tool_name = current_tool_call.function.name
                                if not tool_name:
                                    logger.error("Tool name is None, skipping tool call")
                                    continue
                                    
                                yield json.dumps({"type": "tool_start", "tool": tool_name}) + "\n"
                                
                                try:
                                    result = await process_tool_call(current_tool_call, tool_args)
                                    yield json.dumps({
                                        "type": "tool_end",
                                        "tool": tool_name,
                                        "result": result["result"]
                                    }) + "\n"
                                    
                                    # Update messages with tool call and result
                                    messages.extend([
                                        {
                                            "role": "assistant",
                                            "content": collected_content,
                                            "tool_calls": [{
                                                "id": result["id"],
                                                "type": "function",
                                                "function": {
                                                    "name": tool_name,
                                                    "arguments": result["arguments"]
                                                }
                                            }]
                                        },
                                        {
                                            "role": "tool",
                                            "tool_call_id": result["id"],
                                            "content": result["result"]
                                        }
                                    ])
                                    
                                    # Get final response after tool call
                                    final_response = client.chat.completions.create(
                                        model="gpt-4o",
                                        messages=convert_to_openai_messages(messages),
                                        tools=openai_tools,
                                        tool_choice="none",
                                        stream=True
                                    )
                                    
                                    for chunk in final_response:
                                        if chunk.choices[0].delta.content:
                                            yield json.dumps({
                                                "type": "content",
                                                "content": chunk.choices[0].delta.content
                                            }) + "\n"
                                    
                                    # Reset for next potential tool call
                                    current_tool_call = None
                                    accumulated_args = ""
                                    
                                except Exception as tool_error:
                                    error_msg = f"Error executing tool {tool_name}: {str(tool_error)}"
                                    logger.error(error_msg)
                                    yield json.dumps({"type": "error", "content": error_msg}) + "\n"
                                    current_tool_call = None
                                    accumulated_args = ""
                                    
                        except json.JSONDecodeError:
                            # Continue accumulating if JSON is incomplete
                            pass
                        
    except Exception as e:
        logger.error(f"Error in stream_response: {e}")
        logger.error(f"Error details: {str(e)}")
        yield json.dumps({"type": "error", "content": str(e)}) + "\n"

async def handle_agent_interaction(messages: List[Dict], openai_tools: List[Dict], stream: bool = True) -> Dict[str, Any]:
    """Handle non-streaming agent interactions."""
    try:
        if stream:
            return stream_response(messages, openai_tools)
            
        tool_results = []
        max_iterations = 5
        
        for iteration in range(max_iterations):
            logger.info(f"Conversation iteration {iteration + 1}/{max_iterations}")
            
            try:
                response = client.chat.completions.create(
                    model="gpt-4o",
                    messages=convert_to_openai_messages(messages),
                    tools=openai_tools,
                    tool_choice="auto"
                )
            except Exception as e:
                error = AgentError.from_pydantic_ai_error(e)
                
                if not retry_strategy.should_retry(error):
                    raise
                
                retry_strategy.record_error(error)
                delay = retry_strategy.get_next_delay()
                logger.warning(f"Retrying OpenAI API call after {delay} seconds (attempt {retry_strategy.current_retry})")
                await asyncio.sleep(delay)
                continue
            
            message = response.choices[0].message
            
            if not message.tool_calls:
                return {
                    "response": message.content,
                    "tool_results": tool_results
                }
            
            for tool_call in message.tool_calls:
                try:
                    if not tool_call.function.arguments:
                        error = AgentError(
                            error_type="EMPTY_ARGUMENTS",
                            error_message=f"Tool {tool_call.function.name} was called with empty arguments",
                            context={"tool_call": tool_call},
                            retryable=False,
                            max_retries=0,
                            retry_delay=0
                        )
                        logger.error(error.error_message)
                        continue
                    
                    tool_args = json.loads(tool_call.function.arguments)
                    if not tool_args:
                        error = AgentError(
                            error_type="EMPTY_PARSED_ARGUMENTS",
                            error_message=f"Tool {tool_call.function.name} was called with empty parsed arguments",
                            context={"tool_call": tool_call, "tool_args": tool_args},
                            retryable=False,
                            max_retries=0,
                            retry_delay=0
                        )
                        logger.error(error.error_message)
                        continue
                        
                    result = await process_tool_call(tool_call, tool_args)
                    tool_results.append({
                        "tool": result["tool"],
                        "result": result["result"]
                    })
                    
                    messages.extend([
                        {
                            "role": "assistant",
                            "content": message.content,
                            "tool_calls": [{
                                "id": result["id"],
                                "type": "function",
                                "function": {
                                    "name": result["tool"],
                                    "arguments": result["arguments"]
                                }
                            }]
                        },
                        {
                            "role": "tool",
                            "tool_call_id": result["id"],
                            "content": result["result"]
                        }
                    ])
                    
                except Exception as e:
                    error = AgentError.from_pydantic_ai_error(e)
                    logger.error(f"Error processing tool call: {str(e)}")
                    continue
        
        logger.info("Getting final response")
        final_response = client.chat.completions.create(
            model="gpt-4o",
            messages=convert_to_openai_messages(messages),
            tools=openai_tools,
            tool_choice="none"
        )
        
        response_data = {
            "response": final_response.choices[0].message.content,
            "tool_results": tool_results
        }
        logger.info(f"Response data: {response_data}")
        return response_data
        
    except Exception as e:
        logger.error(f"Error in agent interaction: {e}")
        logger.error(f"Error details: {str(e)}")
        raise 