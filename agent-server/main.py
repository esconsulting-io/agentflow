import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import List, Union, Optional, Dict, Any
from collections.abc import AsyncGenerator
from datetime import datetime

# Import core components
from core.config import MASTER_AGENT_NAME

# Import framework components needed by endpoints
from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse

# Import the enhanced logger
from framework.enhanced_logger import LogEventType, get_logger, conversation_id_var, message_id_var, json_serialize_default
from framework.models import AgentRequest, AgentResponse, HistoryMessage, MessageRole, NonStreamingAgentOutput, ChunkType
from pydantic import BaseModel, Field

from prompts import get_system_prompt
from enum import Enum
from framework.registry import agent_registry
from framework.models import ChunkType
import os
from dotenv import load_dotenv

# --- Trigger Bootstrap ---
# Importing this module executes the bootstrap_app() function within it

# Get the enhanced logger
logger = get_logger()

# Configure module logger
module_logger = logging.getLogger(__name__)
module_logger.setLevel(logging.INFO)

# Set logger to INFO level to see startup logs
logger.set_verbosity(logging.DEBUG)

# Log startup information
logger.info("Success Agents server starting up", event=LogEventType.SYSTEM_INFO)

# Set Log Level AFTER settings are potentially loaded
log_level_env = os.getenv("LOG_LEVEL")
if log_level_env:
    log_level_to_set = log_level_env
    # logger.debug((f"LOG_LEVEL environment variable found: '{log_level_env}'"))
else:
    log_level_to_set = "INFO"
    # logger.debug(f"LOG_LEVEL environment variable not set. Defaulting log level to {log_level_to_set} for development.")
    
try:
    logger.set_verbosity(log_level_to_set)
    logger.info(f"Log level set to {log_level_to_set.upper()}")
except ValueError as e:
    logger.set_verbosity(logging.INFO) # Fallback to INFO on error
    logger.warning(f"Invalid LOG_LEVEL '{log_level_to_set}': {e}. Defaulting to INFO.")

# --- Lifespan Event Handler ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler"""
     # Initialize application
    from core.startup import initialize_app
    services = await initialize_app()
    
    #Initialize f
    yield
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


class ToolAPIResponse(BaseModel):
    """Response model for a single tool's details."""
    name: str
    description: str
    inputSchema: dict | None = Field(alias="input_schema_openai", default=None)
    tags: list[str] | None = []
    group: str | None = "Other"
    icon: str | None = None
    agent_name: str | None = None

    class Config:
        populate_by_name = True


class AgentInfoResponse(BaseModel):
    """Response model for basic agent information."""
    name: str
    description: str | None = None
    icon: str | None = None
    tool_count: int = 0


@app.get("/")
async def root():
    """Root endpoint to check if the server is running."""
    return {"status": "ok", "message": "Server is running"}


@app.get("/agents", response_model=List[AgentInfoResponse])
async def list_agents_endpoint():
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
async def list_agent_tools_endpoint(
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
async def agent_interaction(
    fastapi_request: Request,
    agent_request: AgentRequest,
) -> Union[StreamingResponse, JSONResponse]:

    master_agent = agent_registry.get(MASTER_AGENT_NAME)
    if master_agent is None:
        # This is a server configuration error, should be logged critically.
        logger.critical(f"CRITICAL: Master agent '{MASTER_AGENT_NAME}' not found in registry. Endpoint '/agent' cannot function.")
        raise HTTPException(status_code=503, detail=f"Master agent '{MASTER_AGENT_NAME}' is not available.")

    conversation_id = agent_request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = agent_request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    # Set context vars for logging
    cv_token_conv = conversation_id_var.set(conversation_id)
    cv_token_msg = message_id_var.set(message_id)

    logger.info(
        f"Agent interaction request received. Stream: {agent_request.stream}. Message preview: '{str(agent_request.message)[:100]}...'",
        extra={
            "conversation_id": conversation_id, "message_id": message_id, 
            "agent_name": MASTER_AGENT_NAME, "stream_requested": agent_request.stream
        }
    )

    try:
        agent_run_generator = master_agent.run(
            message=agent_request.message,
            history=agent_request.history,
            stream=agent_request.stream,
            conversation_id=conversation_id,
            message_id=message_id,
        )

        if agent_request.stream:
            async def sse_event_generator():
                stream_item_count = 0
                try:
                    async for item in agent_run_generator:
                        stream_item_count += 1
                        logger.debug(f"Streaming item {stream_item_count}: type '{item.get('type', 'N/A')}'", 
                                     extra={"conversation_id": conversation_id, "message_id": message_id})
                        yield f"data: {json.dumps(item, default=json_serialize_default)}\n\n"
                    logger.info(f"SSE stream completed. Total items streamed: {stream_item_count}.", 
                                extra={"conversation_id": conversation_id, "message_id": message_id})
                except Exception as e_stream_gen:
                    logger.error(f"Error within SSE event generator: {e_stream_gen}", 
                                 extra={"conversation_id": conversation_id, "message_id": message_id}, exc_info=True)
                    error_event = {"type": "error", "error_origin": "sse_generator", "error": "Streaming generation error", "details": str(e_stream_gen)}
                    yield f"data: {json.dumps(error_event)}\n\n"
            
            return StreamingResponse(sse_event_generator(), media_type="text/event-stream")
        else: # Non-streaming path
            all_yielded_items: List[Union[Dict[str, Any], AgentResponse]] = []
            async for item in agent_run_generator:
                all_yielded_items.append(item)

            reasoning_blocks_collected: List[Dict[str, Any]] = []
            reflection_assessments_collected: List[Dict[str, Any]] = []
            final_agent_response_obj: Optional[AgentResponse] = None
            error_payload_from_agent: Optional[dict] = None

            for item in all_yielded_items:
                if isinstance(item, AgentResponse):
                    final_agent_response_obj = item 
                elif isinstance(item, dict):
                    item_type = item.get("type")
                    
                    # Directly use the Enum members. Python will error if they don't exist.
                    if item_type == ChunkType.REASONING_BLOCK_COMPLETE.value:
                        reasoning_blocks_collected.append(item)
                    elif item_type == ChunkType.REFLECTION_ASSESSMENT_COMPLETE.value:
                        reflection_assessments_collected.append(item)
                    elif item_type == ChunkType.ERROR_CHUNK.value:
                        error_payload_from_agent = item 
                        logger.error(f"Agent yielded an error in non-streaming mode: {error_payload_from_agent}", 
                                     extra={"conversation_id": conversation_id, "message_id": message_id})
                        break 
                    else:
                        logger.debug(f"Non-streaming: collected intermediate dict item: type '{item_type}'", 
                                     extra={"conversation_id": conversation_id, "message_id": message_id})
                else:
                     logger.warning(f"Non-streaming: received unexpected item type {type(item)} from agent.run.",
                                    extra={"conversation_id": conversation_id, "message_id": message_id})
            
            if error_payload_from_agent:
                err_details = error_payload_from_agent.get("error", {})
                raise HTTPException(status_code=500, detail=err_details.get("message", "Agent processing error (non-stream)"))

            if final_agent_response_obj:
                logger.info(
                    f"Non-streaming interaction successful. Preview: '{str(final_agent_response_obj.content)[:70]}...'",
                    extra={"conversation_id": conversation_id, "message_id": message_id, "reasoning_blocks_count": len(reasoning_blocks_collected), "reflection_assessments_count": len(reflection_assessments_collected)}
                )
                # Return using the Pydantic model for structured output
                return NonStreamingAgentOutput(
                    reasoning_blocks=reasoning_blocks_collected,
                    reflection_assessments=reflection_assessments_collected,
                    final_response=final_agent_response_obj,
                    conversation_id=conversation_id,
                    message_id=message_id
                )
            else:
                logger.error(
                    "Non-streaming: Agent run completed without a final AgentResponse or an explicit error chunk.",
                     extra={"conversation_id": conversation_id, "message_id": message_id}
                )
                raise HTTPException(status_code=500, detail="Internal error: Agent did not produce a final response in non-streaming mode.")

    except HTTPException: 
        raise
    except Exception as e: 
        logger.exception(f"Unhandled error in /agent endpoint: {e}", extra={"conversation_id": conversation_id, "message_id": message_id})
        return JSONResponse(
            status_code=500,
            content={"type": "error", "error_origin": "endpoint_handler", "error": "Unhandled agent interaction error", "details": str(e), "conversation_id": conversation_id, "message_id": message_id}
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
        # logger.info(f"Attempted to kill existing process on port {port}", event=LogEventType.SYSTEM_INFO)
    except Exception as kill_err:
        logger.warning(f"Could not kill process on port {port}: {kill_err}", event=LogEventType.SYSTEM_WARNING)


if __name__ == "__main__":
    import uvicorn

    port = 8000
    try:
        kill_process_on_port(port)
        logger.info(f"Starting Uvicorn server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
    except Exception as e:
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR)
        print(f"Error starting server: {e}")
