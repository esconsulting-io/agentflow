from mcp.server.fastmcp import FastMCP
from typing import List, Optional, Dict, Any, Callable

# Create a shared MCP instance
mcp = FastMCP(name="agentic_prototype")

# Dictionary to store tool metadata
tool_metadata = {}

def tool(
    tags: Optional[List[str]] = None,
    group: Optional[str] = None
) -> Callable:
    """
    Enhanced tool decorator that supports tags and groups.
    
    Args:
        tags: Optional list of tags for the tool
        group: Optional group name for the tool
        
    Returns:
        Callable: Decorated function
    """
    def decorator(func: Callable) -> Callable:
        # Apply the original MCP tool decorator
        decorated_func = mcp.tool()(func)
        
        # Store metadata
        tool_name = decorated_func.__name__
        tool_metadata[tool_name] = {
            "tags": tags or [],
            "group": group or "Other"
        }
        
        return decorated_func
    
    return decorator

__all__ = ['FastMCP', 'mcp', 'tool', 'tool_metadata'] 