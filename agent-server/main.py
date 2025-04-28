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
# Import tracer AND the formatter class
from framework.request_tracer import get_tracer, RequestLogFormatter 

# Import core components
from core import master_agent # Still need master_agent for endpoints

# --- Trigger Bootstrap --- 
# Importing this module executes the bootstrap_app() function within it
import core.bootstrap 

# Configure logging
# Basic Formatter (for standard app console logs)
console_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

# Configure 'app.main' logger (Console - Standard Format)
app_logger = logging.getLogger('app.main') 
app_logger.setLevel(logging.INFO) 
app_logger.propagate = False
if not app_logger.handlers:
    stream_handler_app = logging.StreamHandler()
    stream_handler_app.setFormatter(console_formatter)
    app_logger.addHandler(stream_handler_app)

# Configure 'request_tracer' logger (Console - JSON Format)
trace_logger = logging.getLogger('request_tracer') 
trace_logger.setLevel(logging.DEBUG) # Ensure DEBUG level for tracer
trace_logger.propagate = False
# Remove any existing handlers first (important for hot-reload)
if trace_logger.hasHandlers():
    trace_logger.handlers.clear()
# Add stream handler with JSON formatter 
stream_handler_tracer = logging.StreamHandler()
stream_handler_tracer.setFormatter(RequestLogFormatter())
trace_logger.addHandler(stream_handler_tracer)

app_logger.info(f"Logging Configured: 'app.main' -> Console (Text), 'request_tracer' -> Console (JSON)")
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

logger.info("Logging configured in main.py")
logger.info(f"Master agent '{master_agent.name}' should be ready.")

# --- Lifespan Event Handler --- 
@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- REMOVE Core Component Init ---
    # app_logger.info("Lifespan startup: Initializing core components...")
    # try:
    #     from core.config import initialize_core_components
    #     await initialize_core_components() 
    #     app_logger.info("Core component initialization complete.")
    # except Exception as core_init_err:
    #     app_logger.exception("Core component initialization failed! Server might not function correctly.")
    # --- End Core Component Init ---

    app_logger.info("Lifespan startup: Initializing application tools (if any)...")
    
    # --- Tool Finalization --- RESTORED (but previously commented out)
    app_logger.info("Starting Tool Finalization...") 
    from framework.registry import finalize_tool_registrations 
    from core.bootstrap import get_registered_agents
    
    # Get agents after waiting for bootstrap to complete
    agents_to_finalize = await get_registered_agents()
    
    if not agents_to_finalize:
        app_logger.error("AGENT REGISTRY IS EMPTY AT STARTUP! Tools cannot be finalized.")
    else:
        # Log the names of agents being finalized
        app_logger.info(f"Finalizing tools for ALL agents found in registry: {[agent.name for agent in agents_to_finalize]}")
        # --- UNCOMMENT FINALIZATION CALL --- 
        finalize_tool_registrations(agents_to_finalize)
        app_logger.info("Tool finalization attempt complete.") # Log completion
    # --- End Tool Finalization ---
    
    app_logger.info("Lifespan startup complete.")
    yield # Application runs after yield
    # Code to run on shutdown (if any)
    app_logger.info("Lifespan shutdown: Cleaning up...")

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
        app_logger.info(f"Master agent '{master_agent.name}' has {len(agent_tools)} tools.")
        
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
        
        app_logger.info(f"Returning {len(response_tools)} tools via /tools endpoint")
        return response_tools
    except Exception as e:
        app_logger.error(f"Error listing tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/agent")
async def agent_interaction(request: AgentRequest) -> Dict[str, Any]:
    """Handles agent interactions, delegating core logic to master_agent.run."""
    tracer = get_tracer() # This will use trace_logger -> console (JSON)
    try:        
        # This log call uses trace_logger -> console (JSON)
        tracer.log(
            "Received agent request",
            {
                "message": request.message,
                "enabled_tools": request.enabled_tools,
                "history_length": len(request.history),
                "stream": request.stream
            },
            level="INFO"
        )
        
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
            tracer.log(
                "Added system prompt",
                {"prompt": custom_prompt},
                agent="MasterAgent",
                level="DEBUG" # Will show if DEBUG level is working
            )
        
        # Call the master agent's run method
        agent_result = await master_agent.run(
            message=request.message,
            history=history,
            stream=request.stream
        )
        
        # Handle streaming response
        if request.stream:
             async def format_stream():
                async for chunk in agent_result:
                     # BaseAgent._run_conversation_streaming yields dicts
                     if isinstance(chunk, dict):
                          # Uses trace_logger -> console (JSON)
                          tracer.log(
                              "Stream chunk",
                              {"chunk": chunk},
                              agent="MasterAgent",
                              level="DEBUG"
                          )
                          yield f"data: {json.dumps(chunk)}\n\n"
                     else:
                          # Log unexpected chunk type
                          # Uses trace_logger -> console (JSON)
                          tracer.log(
                              "Unexpected chunk type",
                              {"type": str(type(chunk))},
                              level="WARNING",
                              agent="MasterAgent"
                          )
                          yield f"data: {json.dumps({'type': 'error', 'error': 'Unexpected stream chunk format'})}\n\n"
                # Yield a final stream end marker
                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
             # Correct indentation for the return statement
             return StreamingResponse(format_stream(), media_type="text/event-stream")
        # Handle non-streaming response
        else:
            if isinstance(agent_result, dict):
                 # Uses trace_logger -> console (JSON)
                tracer.log(
                    "Non-streaming response",
                    {"result": agent_result},
                    agent="MasterAgent",
                    level="INFO"
                )
                return agent_result
            else:
                 # Uses trace_logger -> console (JSON)
                tracer.log(
                    "Invalid response type",
                    {"type": str(type(agent_result))},
                    level="ERROR",
                    agent="MasterAgent"
                )
                raise HTTPException(status_code=500, detail="Internal server error: Unexpected agent response format.")
        
    except Exception as e:
        # Log detailed error via trace_logger -> console (JSON)
        trace_logger.error(f"Error in agent interaction: {e}", exc_info=True) 
        # Log basic error via app_logger -> console (Text)
        app_logger.error(f"Error in agent interaction (see JSON trace log for details): {e}") 
        raise HTTPException(status_code=500, detail=str(e))

def kill_process_on_port(port: int):
    """Kill any process running on the specified port."""
    import subprocess
    try:
        # For macOS (since you're on darwin)
        cmd = f"lsof -ti tcp:{port} | xargs kill -9"
        subprocess.run(cmd, shell=True)
        app_logger.info(f"Killed existing process on port {port}")
    except Exception as e:
        app_logger.warning(f"No process was running on port {port}")

if __name__ == "__main__":
    import uvicorn
    port = 8000
    try:
        # Kill any existing process on port 8000 - COMMENTED OUT FOR TESTING
        kill_process_on_port(port)
        print("Starting server on port 8000...")
        app_logger.info(f"Starting server on port {port}... (Uvicorn log_config=None)")
        uvicorn.run(app, host="0.0.0.0", port=port)
    except Exception as e:
        # Log startup error via app_logger -> console (Text)
        print(f"Error starting server: {e}")
        app_logger.exception(f"Error starting server: {e}") 