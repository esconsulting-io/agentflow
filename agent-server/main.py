import os
import logging
import importlib
import pkgutil
from typing import List, Dict, Any, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from tools import mcp, tool_metadata
from services import openai_agent

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# Test log to verify configuration
logger.debug("Logging initialized")

# Automatically import all tools from the tools directory
def load_tools():
    """Dynamically load all tool modules from the tools package and its subdirectories."""
    import tools
    tools_path = os.path.dirname(tools.__file__)
    logger.info(f"Loading tools from: {tools_path}")
    
    # Load modules from the main tools directory
    for _, name, _ in pkgutil.iter_modules([tools_path]):
        if name not in ['mcp', '__init__']:  # Skip mcp and __init__
            try:
                importlib.import_module(f'tools.{name}')
                logger.info(f"Loaded tool module: {name}")
            except Exception as e:
                logger.error(f"Failed to load tool module {name}: {e}")
    
    # Load modules from subdirectories
    for item in os.listdir(tools_path):
        subdir_path = os.path.join(tools_path, item)
        if os.path.isdir(subdir_path) and not item.startswith('__'):
            # Check if it's a Python package (has __init__.py)
            if os.path.exists(os.path.join(subdir_path, '__init__.py')):
                try:
                    # Import the package
                    importlib.import_module(f'tools.{item}')
                    logger.info(f"Loaded tool package: {item}")
                    
                    # Load modules from the subdirectory
                    for _, name, _ in pkgutil.iter_modules([subdir_path]):
                        if name not in ['__init__']:
                            try:
                                importlib.import_module(f'tools.{item}.{name}')
                                logger.info(f"Loaded tool module: {item}.{name}")
                            except Exception as e:
                                logger.error(f"Failed to load tool module {item}.{name}: {e}")
                except Exception as e:
                    logger.error(f"Failed to load tool package {item}: {e}")

# Load all tools
load_tools()

# Initialize FastAPI app
app = FastAPI()

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allows all origins
    allow_credentials=True,
    allow_methods=["*"],  # Allows all methods
    allow_headers=["*"],  # Allows all headers
)

class ToolRequest(BaseModel):
    name: str
    parameters: Dict[str, Any]

class ToolResponse(BaseModel):
    result: Any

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
    """List all available tools and their metadata."""
    try:
        tools = await mcp.list_tools()
        logger.info(f"Found {len(tools)} tools")
        logger.info(f"Tool metadata: {tool_metadata}")
        
        result = [{
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.inputSchema,
            "tags": tool_metadata.get(tool.name, {}).get("tags", []),
            "group": tool_metadata.get(tool.name, {}).get("group", "Other")
        } for tool in tools]
        
        logger.info(f"Returning {len(result)} tools with metadata")
        return result
    except Exception as e:
        logger.error(f"Error listing tools: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/tools/{tool_name}")
async def execute_tool(tool_name: str, parameters: Dict[str, Any]):
    """Execute a specific tool with the given parameters."""
    try:
        result = await mcp.call_tool(tool_name, parameters)
        return result
    except Exception as e:
        logger.error(f"Error executing tool {tool_name}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/agent")
async def agent_interaction(request: AgentRequest) -> Dict[str, Any]:
    """Handle agent interactions using OpenAI's function calling."""
    try:
        mcp_tools = await mcp.list_tools()
        logger.info(f"Agent using {len(mcp_tools)} tools")
        
        # Convert MCP tools to OpenAI format
        openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["inputSchema"]
                }
            }
            for tool in [tool.model_dump() for tool in mcp_tools]
        ]
        
        # Initialize conversation with history and current message
        history = [msg.model_dump() for msg in request.history]
        messages = history + [{"role": "user", "content": request.message}]
        
        # If streaming is requested, return StreamingResponse
        if request.stream:
            return StreamingResponse(
                openai_agent.stream_response(messages, openai_tools),
                media_type="text/event-stream"
            )
        
        # Handle non-streaming response
        return await openai_agent.handle_agent_interaction(messages, openai_tools, stream=False)
        
    except Exception as e:
        logger.error(f"Error in agent interaction: {e}")
        logger.error(f"Error details: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

def kill_process_on_port(port: int):
    """Kill any process running on the specified port."""
    import subprocess
    try:
        # For macOS (since you're on darwin)
        cmd = f"lsof -ti tcp:{port} | xargs kill -9"
        subprocess.run(cmd, shell=True)
        logger.info(f"Killed existing process on port {port}")
    except Exception as e:
        logger.warning(f"No process was running on port {port}")

if __name__ == "__main__":
    import uvicorn
    port = 8000
    try:
        # Kill any existing process on port 8000
        kill_process_on_port(port)
        logger.info(f"Starting server on port {port}...")
        uvicorn.run(app, host="0.0.0.0", port=port)
    except Exception as e:
        logger.error(f"Error starting server: {e}") 