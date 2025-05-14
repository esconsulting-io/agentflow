import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import List
from collections.abc import AsyncGenerator

# Import core components
import core.bootstrap # Try this more direct import as well
from core.bootstrap import agent_registry
from core.config import settings
from core import settings, MASTER_AGENT_NAME

# Import framework components needed by endpoints
from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

# Import the enhanced logger
from framework.enhanced_logger import LogEventType, get_logger, conversation_id_var, message_id_var, json_serialize_default
from framework.models import AgentRequest, AgentResponse, HistoryMessage, MessageRole
from prompts import get_system_prompt
from pydantic import BaseModel, Field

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
if settings and hasattr(settings, "LOG_LEVEL"):
    log_level_str = settings.LOG_LEVEL
    try:
        logger.set_verbosity(log_level_str)
        logging.info(f"Log level set to {log_level_str} from settings.")
    except ValueError as e:  # Catch potential error from set_verbosity
        logger.set_verbosity(logging.INFO)
        logging.warning(f"Invalid LOG_LEVEL '{log_level_str}' in settings: {e}. Defaulting to INFO.")
else:
    logger.set_verbosity(logging.INFO)  # Default if not set in config
    logging.info("Log level not found in settings, defaulting to INFO.")

logger.info(f"MAIN.PY TOP LEVEL: 'core' module ID: {id(core)}")
logger.info(f"MAIN.PY TOP LEVEL: initial core.master_agent value: {getattr(core, 'master_agent', 'AttributeNotSetYet')} (id: {id(getattr(core, 'master_agent', None))})")

# --- Lifespan Event Handler ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Lifespan event: STARTUP", event=LogEventType.SYSTEM_INFO)
    # Bootstrap runs when core.bootstrap is imported.
    # Await the bootstrap task to ensure all async parts are done before serving.
    await core.bootstrap.get_registered_agents()
    logger.info(f"Lifespan: Bootstrap task awaited. core.master_agent: {core.master_agent} (id: {id(core.master_agent)})")

    if hasattr(logger, 'disable_startup_mode'): # If your logger has this
        logger.disable_startup_mode()
    logger.info("Lifespan startup complete.", event=LogEventType.SYSTEM_INFO)
    yield
    logger.info("Lifespan event: SHUTDOWN", event=LogEventType.SYSTEM_INFO)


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


@app.get("/tools", response_model=list[ToolAPIResponse], deprecated=True)
async def list_master_tools_endpoint():
    """DEPRECATED: List tools registered ONLY with the master agent. Use /agents/MasterAgent/tools instead."""
    logger.warning("Deprecated /tools endpoint called. Use /agents/MasterAgent/tools instead.")
    if not core.master_agent:
        raise HTTPException(status_code=503, detail="Master agent not initialized")
    return await list_agent_tools_endpoint(agent_name=core.master_agent.name)


@app.post("/agent", response_model=None)
async def agent_interaction(
    request: AgentRequest,
) -> StreamingResponse | AgentResponse:
    """Handles agent interactions."""
    logger.info("AGENT_INTERACTION_ENTRY_POINT")
    logger.info(f"AGENT_INTERACTION: 'core' module ID: {id(core)}")
    logger.info(f"AGENT_INTERACTION: current core.master_agent value: {getattr(core, 'master_agent', 'AttributeNotSetYet')} (id: {id(getattr(core, 'master_agent', None))})")

    if core.master_agent is None: 
        logger.error("/agent endpoint called but master agent is None.") 
        raise HTTPException(status_code=503, detail="Master agent not initialized")
    else:
        logger.info("AGENT_INTERACTION: core.master_agent is NOT None.") 

    # Setup Context
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    cv_token_conv = conversation_id_var.set(conversation_id)
    cv_token_msg = message_id_var.set(message_id)

    try:
        # Prepare History
        history_for_agent = request.history
        if not any(getattr(msg, "role", None) == "system" for msg in history_for_agent):
            system_prompt = get_system_prompt(agent_type=core.master_agent.name)
            history_for_agent.insert(0, HistoryMessage(role=MessageRole.SYSTEM, content=system_prompt))

        # Call Agent
        agent_result = await core.master_agent.run(
            message=request.message,
            history=history_for_agent,
            stream=request.stream,
            conversation_id=conversation_id,
            message_id=message_id,
        )

        # Handle Response
        if request.stream:
            if not isinstance(agent_result, AsyncGenerator):
                logger.error("Agent run (stream=True) returned non-generator", data={"type": type(agent_result)})
                raise HTTPException(status_code=500, detail="Internal error: Invalid stream response")

            async def stream_generator():
                logger.debug("Starting SSE stream generator")
                try:
                    async for chunk in agent_result:
                        if isinstance(chunk, dict):
                            yield f"data: {json.dumps(chunk, default=json_serialize_default)}\n\n"
                        else:
                            logger.warning(f"Unexpected chunk type in stream: {type(chunk)}")
                            yield f"data: {json.dumps({'type': 'error', 'error': 'Unexpected stream chunk format'})}\n\n"
                except Exception as stream_err:
                    logger.error(f"Error during response streaming: {stream_err}", exc_info=True)
                    try:
                        yield f"data: {json.dumps({'type': 'error', 'error': {'message': f'Streaming error: {stream_err}', 'type': type(stream_err).__name__}})}\n\n"
                    except Exception as final_err:
                        logger.error(f"Failed to yield final stream error chunk: {final_err}")
                finally:
                    logger.debug("Finished SSE stream generator")

            return StreamingResponse(stream_generator(), media_type="text/event-stream")
        else:
            if not isinstance(agent_result, AgentResponse):
                logger.error("Agent run (stream=False) returned non-AgentResponse", data={"type": type(agent_result)})
                raise HTTPException(status_code=500, detail="Internal error: Invalid non-stream response")
            logger.info("Returning non-streaming AgentResponse")
            return agent_result

    except Exception as e:
        logger.exception(f"Error during agent interaction: {e}")
        raise HTTPException(status_code=500, detail=f"Agent interaction failed: {str(e)}")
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
        logger.info(f"Attempted to kill existing process on port {port}", event=LogEventType.SYSTEM_INFO)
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
