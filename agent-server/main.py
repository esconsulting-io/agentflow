import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import List, Union, Optional, Dict, Any
from collections.abc import AsyncGenerator
# from datetime import datetime

# Import core components
from core.config import MASTER_AGENT_NAME

# Import framework components needed by endpoints
from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Import the enhanced logger
from framework.enhanced_logger import (
    LogEventType, 
    get_logger, 
    conversation_id_var, 
    message_id_var, 
    json_serialize_default
)
from framework.models import (
    AgentRequest,
    AgentInfoResponse, 
    ToolAPIResponse,
    ChunkType,
    AgentErrorResponse,
    ErrorOrigin,
    StreamingResponse,
    NonStreamingResponse,
    create_error_chunk
)
from pydantic import BaseModel, Field

from framework.registry import agent_registry
import os

# Get the enhanced logger
logger = get_logger()


# Log startup information
logger.info("Success Agents server starting up", event=LogEventType.SYSTEM_INFO)

# Set Log Level AFTER settings are potentially loaded
log_level = os.getenv("LOG_LEVEL", "INFO")  # Default to INFO if not set
    
try:
    logger.set_verbosity(log_level)
    logger.info(f"Log level set to {log_level.upper()}")
except ValueError as e:
    logger.set_verbosity(logging.INFO)  # Fallback to INFO on error
    logger.warning(f"Invalid LOG_LEVEL '{log_level}': {e}. Defaulting to INFO.")


# --- Lifespan Event Handler ---
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    FastAPI lifespan event handler that manages application startup and shutdown.
    
    This context manager is responsible for:
    1. Initializing core services and components during startup
    2. Providing a clean shutdown process
    
    Args:
        app (FastAPI): The FastAPI application instance
        
    Yields:
        None: The application runs while in the context
        
    Returns:
        AsyncGenerator[None, None]: An async generator that yields control to the application
    """
    # Initialize core services and components
    from core.startup import initialize_app
    services: Dict[str, Any] = await initialize_app()
    
    # Yield control to the application
    yield
    
    # Cleanup during shutdown
    logger.info("Shutting down application...", event=LogEventType.SYSTEM_INFO)


# Initialize FastAPI app WITH the lifespan handler
app = FastAPI(lifespan=lifespan)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allows all origins
    allow_credentials=True,
    allow_methods=["*"],  # Allows all methods
    allow_headers=["*"],  # Allows all headers
)


@app.get("/")
async def root():
    """Root endpoint to check if the server is running."""
    return {"status": "ok", "message": "Server is running"}


@app.get("/agents", response_model=List[AgentInfoResponse])
async def list_agents():
    """List all registered agents."""
    response_agents = []
    if not agent_registry:
        logger.warning("Agent registry is empty when calling /agents.")
        return []

    for agent_name, agent_instance in agent_registry.items():
        try:
            tool_count = len(agent_instance.list_tools(format="internal"))

            # Get description directly from instance, default to None if not set
            description = getattr(agent_instance, 'description', None)

            # Get icon directly from instance, default to None if not set
            # BaseAgent.__init__ sets self.icon if provided
            icon = getattr(agent_instance, 'icon', None)

            response_agents.append(
                AgentInfoResponse(
                    name=agent_name,
                    description=description,
                    icon=icon,
                    tool_count=tool_count
                )
            )
        except Exception as e:
            logger.error(f"Error fetching info for agent '{agent_name}': {e}", exc_info=True)

    logger.info(f"Returning {len(response_agents)} agents via /agents endpoint")
    return response_agents


@app.get("/agents/{agent_name}/tools", response_model=List[ToolAPIResponse])
async def list_agent_tools(
    agent_name: str = Path(..., title="The name of the agent whose tools to list")
):
    """List tools registered with a specific agent."""
    agent_instance = agent_registry.get(agent_name)
    if not agent_instance:
        logger.warning(f"Agent '{agent_name}' not found when calling /agents/{agent_name}/tools.")
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")

    try:
        agent_tools_internal = agent_instance.list_tools(format="internal")
        response_tools = []
        for t_dict in agent_tools_internal:
            t_dict['agent_name'] = agent_name
            try:
                response_tools.append(ToolAPIResponse(**t_dict))
            except Exception as model_err:
                 logger.error(f"Error creating ToolAPIResponse for tool '{t_dict.get('name', 'Unknown')}' in agent '{agent_name}': {model_err}", data=t_dict)

        logger.info(f"Returning {len(response_tools)} tools for agent '{agent_name}' via /agents/{agent_name}/tools endpoint")
        return response_tools
    except Exception as e:
        logger.exception(f"Error listing tools for agent '{agent_name}': {e}")
        raise HTTPException(status_code=500, detail=f"Error listing tools for agent '{agent_name}': {e}")


@app.post("/agent", response_model=None)
async def call_agent(
    agent_request: AgentRequest,
) -> Union[StreamingResponse, NonStreamingResponse, AgentErrorResponse]:
    """
    Main endpoint for agent interactions.
    Handles both streaming and non-streaming responses.
    """
    conversation_id = agent_request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = agent_request.message_id or f"msg_{uuid.uuid4().hex[:8]}"

    # Set context variables for logging
    cv_token_conv = conversation_id_var.set(conversation_id)
    cv_token_msg = message_id_var.set(message_id)

    try:
        # Import ConversationManager
        from framework.conversation.conversation_manager import Conversation

        logger.info(f"Request: '{str(agent_request.message)[:80]}{'...' if len(str(agent_request.message)) > 80 else ''}')")

        if agent_request.stream:
            # Real-time streaming using async queue
            async def generate_sse_events() -> AsyncGenerator[str, None]:
                chunk_queue = asyncio.Queue()
                chunk_count = 0
                planning_count = 0
                
                async def stream_handler(chunk):
                    nonlocal chunk_count, planning_count
                    chunk_count += 1
                    if chunk.type.value in ['planning_start', 'planning_data', 'planning_result', 'planning_end']:
                        planning_count += 1
                        logger.debug(f"SSE: Processing planning chunk {planning_count}: {chunk.type.value}")
                    else:
                        logger.debug(f"SSE: Processing chunk {chunk_count}: {chunk.type.value}")
                    
                    # Put chunk in queue immediately for real-time streaming
                    await chunk_queue.put(chunk)
                
                async def run_conversation():
                    """Run conversation processing in background and signal completion"""
                    try:
                        conversation_manager = Conversation()
                        await conversation_manager.process_message(
                            agent_name=MASTER_AGENT_NAME,
                            message=agent_request.message,
                            conversation_id=conversation_id,
                            message_id=message_id,
                            history=agent_request.history or [],
                            stream_handler=stream_handler
                        )
                    except Exception as e:
                        logger.error(f"Error during conversation processing: {e}", exc_info=True)
                        # Put error chunk in queue
                        error_chunk = create_error_chunk(
                            error_message="Conversation processing error",
                            error_type="ConversationProcessingError", 
                            details=str(e),
                            conversation_id=conversation_id,
                            message_id=message_id
                        )
                        await chunk_queue.put(error_chunk)
                    finally:
                        # Signal completion with sentinel value
                        await chunk_queue.put(None)
                
                # Start conversation processing concurrently
                conversation_task = asyncio.create_task(run_conversation())
                
                try:
                    # Yield chunks immediately as they arrive
                    while True:
                        chunk = await chunk_queue.get()
                        if chunk is None:  # Completion sentinel
                            break
                        
                        # Convert StreamChunk to SSE format and yield immediately
                        from dataclasses import asdict
                        chunk_dict = asdict(chunk)
                        sse_data = f"data: {json.dumps(chunk_dict, default=json_serialize_default)}\n\n"
                        yield sse_data
                    
                    logger.info(f"SSE: Finished streaming. Total chunks: {chunk_count}, Planning chunks: {planning_count}")
                except Exception as e:
                    logger.error(f"Error during SSE streaming: {e}", exc_info=True)
                    # Attempt to yield error to client
                    error_chunk = create_error_chunk(
                        error_message="SSE streaming error",
                        error_type="SSEStreamingError", 
                        details=str(e),
                        conversation_id=conversation_id,
                        message_id=message_id
                    )
                    yield f"data: {json.dumps(error_chunk)}\n\n"
                finally:
                    # Ensure conversation task is completed
                    await conversation_task
            
            from fastapi.responses import StreamingResponse as FastAPIStreamingResponse
            return FastAPIStreamingResponse(
                generate_sse_events(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",  # Disable nginx buffering
                }
            )
        else:
            # Non-streaming: Still use ConversationManager but collect all chunks
            conversation_manager = Conversation()
            all_chunks = []
            
            async def collecting_stream_handler(chunk):
                from dataclasses import asdict
                all_chunks.append(asdict(chunk))
            
            # Use ConversationManager for non-streaming as well
            await conversation_manager.process_message(
                agent_name=MASTER_AGENT_NAME,
                message=agent_request.message,
                conversation_id=conversation_id,
                message_id=message_id,
                history=agent_request.history or [],
                stream_handler=collecting_stream_handler
            )
            
            # Extract relevant information from the chunks to build the final response.
            final_content = ""
            tool_results_list = []
            # Initialize message_id_for_response. Use request_data.message_id if provided, else generate one.
            # This can be updated by a chunk later.
            message_id_for_response = message_id or f"msg_{uuid.uuid4().hex[:8]}"

            for chunk in all_chunks:
                if not isinstance(chunk, dict):
                    from dataclasses import asdict
                    chunk = asdict(chunk)
                if chunk.get("type") == ChunkType.CONTENT.value:
                    final_content += chunk.get("content", "")
                    if chunk.get("tool_results"):
                        # Ensure tool_results are correctly formatted (e.g., as dicts)
                        current_tool_results = chunk.get("tool_results", [])
                        if isinstance(current_tool_results, list):
                            tool_results_list.extend(current_tool_results)
                        else:
                            # Log if format is unexpected, but don't break
                            logger.warning(f"Unexpected tool_results format: {type(current_tool_results)}")
                        
                    # Update message_id if present in the chunk's execution_context
                    if chunk.get("execution_context") and chunk["execution_context"].get("message_id"):
                        message_id_for_response = chunk["execution_context"].get("message_id")
                elif chunk.get("type") == ChunkType.ERROR.value:
                    # If an error chunk is present, create a JSONResponse for the error
                    error_payload = {
                        "error": chunk.get("error", {"message": "Unknown error during non-streaming processing"}),
                        "conversation_id": conversation_id,
                        "message_id": message_id_for_response # Use the potentially updated message_id
                    }
                    logger.error(f"Returning error for non-streaming request: {error_payload}")
                    return JSONResponse(
                        status_code=500, 
                        content=error_payload
                    )
            
            # This is the successful non-streaming response format
            response_payload = {
                "content": final_content,
                "conversation_id": conversation_id,
                "message_id": message_id_for_response, # Use the final determined message_id
                "tool_results": tool_results_list,
                "planning_blocks": [], # Placeholder, adapt if BaseAgent.run provides these
                "reflection_assessments": [] # Placeholder, adapt if BaseAgent.run provides these
            }
            logger.debug(f"Returning successful non-streaming response: {response_payload}")
            return response_payload

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Unhandled error in /agent endpoint: {e}")
        return AgentErrorResponse(
            error_message="Unhandled agent interaction error",
            status_code=500,
            error_type="UnhandledAgentError",
            error_origin=ErrorOrigin.ENDPOINT_HANDLER,
            details=str(e),
            conversation_id=conversation_id,
            message_id=message_id
        )
    finally:
        conversation_id_var.reset(cv_token_conv)
        message_id_var.reset(cv_token_msg)


def kill_process_on_port(port: int):
    """Kill any process running on the specified port."""
    import subprocess

    try:
        # For macOS (since you're on darwin)
        cmd = f"lsof -ti tcp:{port} | xargs kill -9"
        subprocess.run(cmd, shell=True, check=False)
    except Exception as kill_err:
        logger.warning(f"Could not kill process on port {port}: {kill_err}", event=LogEventType.SYSTEM_WARNING)


if __name__ == "__main__":
    import uvicorn

    port = 8000
    try:
        kill_process_on_port(port)
        logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run(
            "main:app", 
            host="0.0.0.0", 
            port=port, 
            reload=False
        )
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
        print(f"Error starting server: {e}")
