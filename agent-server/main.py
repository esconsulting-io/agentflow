import os
import logging
# Remove unused imports related to loading
# import importlib
# import pkgutil 
import json
from typing import List, Dict, Any, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from contextlib import asynccontextmanager # Import asynccontextmanager

# Import framework components needed by endpoints
from framework import BaseAgent 
from error_handling import ToolError 
from prompts import get_system_prompt
# Import the enhanced logger
from framework.enhanced_logger import get_logger, LogEventType

# Import core components
from core import master_agent # Still need master_agent for endpoints

# --- Trigger Bootstrap --- 
# Importing this module executes the bootstrap_app() function within it
import core.bootstrap 

# Get the enhanced logger
logger = get_logger()

# Configure module logger
module_logger = logging.getLogger(__name__)
module_logger.setLevel(logging.INFO) # Changed from DEBUG to INFO

# Set logger to INFO level to see startup logs
logger.set_verbosity(logging.INFO)

# Log startup information
logger.info("Success Agents server starting up", event=LogEventType.SYSTEM_INFO)

# --- Lifespan Event Handler --- 
@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- REMOVE Core Component Init ---
    # logger.info("Lifespan startup: Initializing core components...", event=LogEventType.SYSTEM_INFO)
    # try:
    #     from core.config import initialize_core_components
    #     await initialize_core_components() 
    #     logger.info("Core component initialization complete.", event=LogEventType.SYSTEM_INFO)
    # except Exception as core_init_err:
    #     logger.exception("Core component initialization failed! Server might not function correctly.", event=LogEventType.SYSTEM_ERROR)
    # --- End Core Component Init ---

    logger.info("Lifespan startup: Initializing application tools...", event=LogEventType.SYSTEM_INFO)
    
    # --- Tool Finalization --- RESTORED (but previously commented out)
    logger.info("Starting Tool Finalization...", event=LogEventType.SYSTEM_INFO)
    from framework.registry import finalize_tool_registrations 
    from core.bootstrap import get_registered_agents
    
    # Get agents after waiting for bootstrap to complete
    agents_to_finalize = await get_registered_agents()
    
    if not agents_to_finalize:
        logger.error("AGENT REGISTRY IS EMPTY AT STARTUP! Tools cannot be finalized.", event=LogEventType.SYSTEM_ERROR)
    else:
        # Log the names of agents being finalized
        logger.info(f"Finalizing tools for agents: {[agent.name for agent in agents_to_finalize]}", 
                   event=LogEventType.SYSTEM_INFO)
        # --- UNCOMMENT FINALIZATION CALL --- 
        finalize_tool_registrations(agents_to_finalize)
        logger.info("Tool finalization complete", event=LogEventType.SYSTEM_INFO)
    # --- End Tool Finalization ---
    
    # Disable startup mode and log tool registration summary
    logger.disable_startup_mode()
    
    logger.info("Lifespan startup complete", event=LogEventType.SYSTEM_INFO)
    yield # Application runs after yield
    # Code to run on shutdown (if any)
    logger.info("Lifespan shutdown: Cleaning up...", event=LogEventType.SYSTEM_INFO)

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

class ToolResult(BaseModel):
    tool: str
    result: Any

class HistoryMessage(BaseModel):
    role: str
    content: str
    tool_results: Optional[List[ToolResult]] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None

class AgentRequest(BaseModel):
    message: str
    enabled_tools: List[str] = []
    history: List[HistoryMessage] = []
    stream: bool = True
    context: Optional[Dict[str, Any]] = None  # Added context field for prompt customization
    conversation_id: Optional[str] = None  # Added conversation_id field

class Tool(BaseModel):
    name: str
    description: str
    inputSchema: Dict[str, Any]
    tags: Optional[List[str]] = []
    group: Optional[str] = "Other"

@app.get("/")
async def root():
    """Root endpoint to check if the server is running."""
    return {"status": "ok", "message": "Server is running"}

@app.get("/tools", response_model=List[Tool])
async def list_tools():
    """List all available tools registered directly with the master agent."""
    try:
        # Use master_agent's method to list its tools
        agent_tools = master_agent.list_tools(format='internal') 
        logger.info(f"Master agent has {len(agent_tools)} tools", 
                   event=LogEventType.SYSTEM_INFO,
                   agent="MasterAgent")
        
        # Convert internal format to the Pydantic Tool model
        response_tools = [
             Tool(
                 name=t["name"],
                 description=t["description"],
                 inputSchema=t["input_schema"],
                 tags=t["tags"],
                 group=t["group"]
             ) for t in agent_tools
        ]
        
        logger.info(f"Returning {len(response_tools)} tools via /tools endpoint", 
                   event=LogEventType.SYSTEM_INFO,
                   agent="MasterAgent")
        return response_tools
    except Exception as e:
        logger.exception(f"Error listing tools: {e}", 
                        event=LogEventType.SYSTEM_ERROR,
                        agent="MasterAgent")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/agent")
async def agent_interaction(request: AgentRequest) -> Dict[str, Any]:
    """Handles agent interactions, delegating core logic to master_agent.run."""
    try:        
        # Log the request
        # with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
        #     logger.info("Received agent request", 
        #                event=LogEventType.REQUEST_START,
        #                data={
        #                    "message": request.message,
        #                    "enabled_tools": request.enabled_tools,
        #                    "history_length": len(request.history),
        #                    "stream": request.stream
        #                })
        
        # Get the history in the right format
        history = [msg.model_dump() for msg in request.history]
        
        # If there's no system message in history, add one with enabled tools
        has_system_message = any(msg.get("role") == "system" for msg in history)
        if not has_system_message and request.enabled_tools:
            # Generate a system prompt customized to the enabled tools
            custom_prompt = get_system_prompt(
                agent_type="MasterAgent",
                enabled_tools=request.enabled_tools,
                context=request.context
            )
            # Add system message at the beginning of history
            history.insert(0, {"role": "system", "content": custom_prompt})
            with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
                logger.info("Added system prompt", 
                           event=LogEventType.SYSTEM_INFO,
                           data={"prompt": custom_prompt})
        
        # Call the master agent's run method
        agent_result = await master_agent.run(
            message=request.message,
            history=history,
            stream=request.stream,
            conversation_id=request.conversation_id
        )
        
        # Handle streaming response
        if request.stream:
             async def format_stream():
                async for chunk in agent_result:
                     # BaseAgent._run_conversation_streaming yields dicts
                     if isinstance(chunk, dict):
                          # Only log important events, not every chunk
                        #   if chunk.get("type") in ["tool_start", "tool_end", "error"]:
                            #   with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
                                #   logger.info(f"Stream event: {chunk.get('type')}", 
                                #              event=LogEventType.REQUEST_START,
                                #              data={"chunk": chunk})
                          yield f"data: {json.dumps(chunk)}\n\n"
                     else:
                          # Log unexpected chunk type
                          with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
                              logger.warning("Unexpected chunk type", 
                                            event=LogEventType.SYSTEM_WARNING,
                                            data={"type": str(type(chunk))})
                          yield f"data: {json.dumps({'type': 'error', 'error': 'Unexpected stream chunk format'})}\n\n"
                # Yield a final stream end marker
                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
             # Correct indentation for the return statement
             return StreamingResponse(format_stream(), media_type="text/event-stream")
        # Handle non-streaming response
        else:
            if isinstance(agent_result, dict):
                 with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
                     logger.info("Non-streaming response", 
                                event=LogEventType.REQUEST_END,
                                data={"result": agent_result})
                 return agent_result
            else:
                 with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
                     logger.error("Invalid response type", 
                                 event=LogEventType.REQUEST_ERROR,
                                 data={"type": str(type(agent_result))})
                 raise HTTPException(status_code=500, detail="Internal server error: Unexpected agent response format.")
        
    except Exception as e:
        # Log detailed error
        with logger.with_context(conversation_id=request.conversation_id, agent="MasterAgent"):
            logger.exception(f"Error in agent interaction: {e}", 
                            event=LogEventType.REQUEST_ERROR,
                            data={
                                "error_type": type(e).__name__,
                                "error_details": str(e),
                                "request_data": {
                                    "message": request.message,
                                    "enabled_tools": request.enabled_tools,
                                    "history_length": len(request.history),
                                    "stream": request.stream
                                }
                            })
        raise HTTPException(status_code=500, detail=str(e))

def kill_process_on_port(port: int):
    """Kill any process running on the specified port."""
    import subprocess
    try:
        # For macOS (since you're on darwin)
        cmd = f"lsof -ti tcp:{port} | xargs kill -9"
        subprocess.run(cmd, shell=True)
        logger.info(f"Killed existing process on port {port}", event=LogEventType.SYSTEM_INFO)
    except Exception as e:
        logger.warning(f"No process was running on port {port}", event=LogEventType.SYSTEM_WARNING)

if __name__ == "__main__":
    import uvicorn
    port = 8000
    try:
        # Kill any existing process on port 8000 - COMMENTED OUT FOR TESTING
        kill_process_on_port(port)
        print("Starting server on port 8000...")
        logger.info(f"Starting server on port {port}...", event=LogEventType.SYSTEM_INFO)
        uvicorn.run(app, host="0.0.0.0", port=port)
    except Exception as e:
        # Log startup error
        print(f"Error starting server: {e}")
        logger.exception(f"Error starting server: {e}", event=LogEventType.SYSTEM_ERROR) 