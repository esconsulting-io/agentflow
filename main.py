import os
import importlib
import inspect
from typing import List, Dict, Any, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv
import openai
import asyncio
from tools import mcp
import logging
import json
import prompts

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

# Load environment variables
load_dotenv()

# Initialize OpenAI client
client = openai.OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

# Import tools to register them with the MCP server
import tools.calculator
import tools.weather

# Initialize FastAPI app
app = FastAPI()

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
        return [{"name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema} for tool in tools]
    except Exception as e:
        logger.error(f"Error listing tools: {e}")
        raise HTTPException(status_code=500, detail=str(e))

async def stream_response(messages: List[Dict], openai_tools: List[Dict]):
    try:
        # Convert rich history format to OpenAI format
        openai_messages = []
        for msg in messages:
            if msg.get("role") in ["user", "assistant", "tool"]:
                openai_msg = {
                    "role": msg["role"],
                    "content": msg["content"]
                }
                
                # Include tool calls if present
                if msg.get("tool_calls"):
                    openai_msg["tool_calls"] = msg["tool_calls"]
                
                # Include tool_call_id if present (for tool responses)
                if msg.get("tool_call_id"):
                    openai_msg["tool_call_id"] = msg["tool_call_id"]
                
                openai_messages.append(openai_msg)

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=openai_messages,
            tools=openai_tools,
            tool_choice="auto",
            stream=True
        )
        
        collected_content = ""
        
        for chunk in response:
            if not chunk.choices[0].delta:
                continue
                
            delta = chunk.choices[0].delta
            
            # If we have content, stream it
            if delta.content:
                collected_content += delta.content
                yield json.dumps({"type": "content", "content": delta.content}) + "\n"
            
            # If we have tool calls
            if delta.tool_calls:
                for tool_call in delta.tool_calls:
                    if tool_call.function:
                        tool_name = tool_call.function.name
                        tool_args = eval(tool_call.function.arguments)
                        
                        # Signal tool start
                        yield json.dumps({"type": "tool_start", "tool": tool_name}) + "\n"
                        
                        # Execute tool
                        result = await mcp.call_tool(tool_name, tool_args)
                        
                        # Signal tool end with result
                        yield json.dumps({
                            "type": "tool_end",
                            "tool": tool_name,
                            "result": str(result[0].text) if isinstance(result, list) else str(result)
                        }) + "\n"
                        
                        # Add tool results to conversation
                        messages.extend([
                            {
                                "role": "assistant",
                                "content": collected_content,
                                "tool_calls": [{"id": tool_call.id, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(tool_args)}}]
                            },
                            {
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": json.dumps(result[0].text) if isinstance(result, list) else str(result)
                            }
                        ])
                        
                        # Get final response after tool execution
                        final_response = client.chat.completions.create(
                            model="gpt-4o",
                            messages=messages,
                            stream=True
                        )
                        
                        for final_chunk in final_response:
                            if final_chunk.choices[0].delta.content:
                                yield json.dumps({
                                    "type": "content",
                                    "content": final_chunk.choices[0].delta.content
                                }) + "\n"
                                
    except Exception as e:
        logger.error(f"Error in stream_response: {e}")
        yield json.dumps({"type": "error", "content": str(e)}) + "\n"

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
                stream_response(messages, openai_tools),
                media_type="text/event-stream"
            )
            
        tool_results = []
        max_iterations = 5
        
        # Continue conversation until we get a response without tool calls
        for iteration in range(max_iterations):
            logger.info(f"Conversation iteration {iteration + 1}/{max_iterations}")
            
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=messages,
                tools=openai_tools,
                tool_choice="auto"
            )
            
            message = response.choices[0].message
            
            # If no more tool calls, we have our final response
            if not message.tool_calls:
                return {
                    "response": message.content,
                    "tool_results": tool_results
                }
            
            # Process tool calls and add results to conversation
            for tool_call in message.tool_calls:
                tool_name = tool_call.function.name
                tool_args = eval(tool_call.function.arguments)
                
                logger.info(f"Calling tool: {tool_name} with args: {tool_args}")
                print(f"DEBUG: Calling tool: {tool_name} with args: {tool_args}")
                result = await mcp.call_tool(tool_name, tool_args)
                
                print(f"DEBUG: Tool result type: {type(result)}")
                print(f"DEBUG: Tool result: {result}")
                
                # Extract the actual JSON text from TextContent
                if isinstance(result, list) and len(result) > 0 and hasattr(result[0], 'text'):
                    result_text = result[0].text
                else:
                    result_text = str(result)
                
                print(f"DEBUG: Extracted result: {result_text}")
                
                tool_results.append({
                    "tool": tool_name,
                    "result": result_text
                })
                
                print("DEBUG: Creating messages to append")
                assistant_message = {
                    "role": "assistant",
                    "content": message.content,
                    "tool_calls": [{"id": tool_call.id, "type": "function", "function": {"name": tool_name, "arguments": tool_call.function.arguments}}]
                }
                tool_message = {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": result_text
                }
                
                print(f"DEBUG: Assistant message: {assistant_message}")
                print(f"DEBUG: Tool message: {tool_message}")
                
                messages.extend([assistant_message, tool_message])
                
                logger.info("Messages after extend:")
                for idx, msg in enumerate(messages):
                    logger.info(f"Message {idx}: {msg}")
        
        # If we hit max iterations, get one final response
        logger.info("Getting final response")
        final_response = client.chat.completions.create(
            model="gpt-4o",
            messages=messages,
            tools=openai_tools,
            tool_choice="none"
        )
        
        logger.info(f"Final response type: {type(final_response)}")
        logger.info(f"Final message type: {type(final_response.choices[0].message)}")
        logger.info(f"Final content type: {type(final_response.choices[0].message.content)}")
        
        response_data = {
            "response": final_response.choices[0].message.content,
            "tool_results": tool_results
        }
        logger.info(f"Response data: {response_data}")
        return response_data
        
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