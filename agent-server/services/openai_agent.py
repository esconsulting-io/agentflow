import os
import json
import logging
import asyncio
from typing import List, Dict, Any, AsyncGenerator, Union

from openai import AsyncOpenAI
from dotenv import load_dotenv

# Import components from refactored modules
from .openai_utils import convert_to_openai_messages # Only import what's needed here
from .openai_completions import Completions
from error_handling import AgentError # Keep if used by handle_agent_interaction

# Configure logging
logger = logging.getLogger(__name__)

# --- Initialization --- 

# Load environment variables
load_dotenv()

# Initialize OpenAI client 
client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))

# Initialize the main Completions service
completions_service = Completions(client)

logger.info("OpenAI Agent Service initialized.")

# --- API Helper Functions --- 

async def stream_response(messages: List[Dict], openai_tools: List[Dict]) -> AsyncGenerator[str, None]:
    """Stream responses using the Completions service, formatting for event stream.
    
    Args:
        messages: Conversation history.
        openai_tools: List of enabled tools in OpenAI format (or None to use loaded tools).
        
    Yields:
        JSON strings formatted for Server-Sent Events.
    """
    try:
        openai_messages = convert_to_openai_messages(messages)
        logger.debug(f"Streaming request with {len(openai_messages)} messages and {len(openai_tools) if openai_tools else 'auto'} tools.")

        # Use the initialized completions_service
        async for chunk in completions_service.generate(
            model="gpt-4o", 
            messages=openai_messages, 
            tools=openai_tools, 
            temperature=0.7 
        ):
            if isinstance(chunk, dict):
                # Custom events (tool_start, tool_end, error dicts)
                yield json.dumps(chunk) + "\n"
            else:
                # OpenAI ChatCompletionChunk for content
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    yield json.dumps({
                        "type": "content",
                        "content": chunk.choices[0].delta.content
                    }) + "\n"
                
    except Exception as e:
        logger.exception("Error during stream_response generation") 
        error_payload = {
            "type": "error",
            "content": f"An unexpected error occurred: {str(e)}"
        }
        yield json.dumps(error_payload) + "\n"

async def handle_agent_interaction(messages: List[Dict], openai_tools: List[Dict], stream: bool = True) -> Union[AsyncGenerator[str, None], Dict[str, Any]]:
    """Handle agent interactions, choosing between streaming and non-streaming.
    
    Args:
        messages: Conversation history.
        openai_tools: List of enabled tools in OpenAI format (or tools to be loaded).
                      If None or empty, service might load all tools.
        stream: Whether to stream the response.
        
    Returns:
        An async generator yielding JSON strings if stream=True,
        or a dictionary with the final response if stream=False.
    """
    try:
        if stream:
            # Pass enabled tools directly to stream_response
            return stream_response(messages, openai_tools)
        else:
            logger.debug(f"Handling non-streaming request with {len(messages)} messages.")
            openai_messages = convert_to_openai_messages(messages)
            # Pass the enabled_tools list (openai_tools) to the non-streaming handler
            result_dict = await completions_service.handle_non_streaming(
                model="gpt-4o", 
                messages=openai_messages,
                tools=openai_tools, # Pass the list of enabled tools here
                temperature=0.7
            )
            return result_dict
        
    except Exception as e:
        logger.exception("Error in handle_agent_interaction")
        raise AgentError(f"Failed to handle agent interaction: {e}")

