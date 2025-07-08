"""
Tool Decorator

A decorator for creating tools.

Usage:
    @tool
    def add_numbers(x: int, y: int) -> int:
        '''Add two numbers together.'''
        return x + y
    
    @tool(name="calculator", description="Math operations")
    def multiply(a: float, b: float) -> float:
        '''Multiply two numbers.'''
        return a * b
"""

import inspect
import re
import ast
from typing import Any, Dict, List, Optional, Callable

from pydantic import BaseModel

from ..tools.tool import Tool
from ..models.enums import ExecutionType
from ..streaming.enhanced_logger import get_logger

logger = get_logger()


# === Simple Data Models ===

class ToolExample(BaseModel):
    """Example usage for a tool."""
    input: Dict[str, Any]
    output: Any
    description: Optional[str] = None


# === Helper Functions ===

def extract_param_descriptions(docstring: str) -> Dict[str, str]:
    """
    Extract parameter descriptions from docstring.
    
    Supports Google-style and simple formats:
    
    Args:
        param_name: Description here
        another_param: Another description
    """
    if not docstring:
        return {}
    
    param_descriptions = {}
    
    # Look for Args: section
    args_match = re.search(
        r"Args:(.*?)(?:$|(?:\n\s*\n)|\Z|Returns:|Yields:|Raises:)", 
        docstring, 
        re.DOTALL
    )
    
    if args_match:
        args_text = args_match.group(1).strip()
        # Parse param: description lines
        param_lines = re.findall(r"^\s*(\w+):\s*(.+?)(?=\n\s*\w+:|$)", args_text, re.MULTILINE | re.DOTALL)
        
        for param_name, description in param_lines:
            param_descriptions[param_name.strip()] = description.strip()
    
    return param_descriptions


def extract_examples_from_docstring(docstring: str) -> List[ToolExample]:
    """
    Extract examples from docstring in simple format:
    
    Examples:
        >>> add_numbers(x=5, y=3)
        8
    """
    if not docstring:
        return []
    
    examples = []
    
    # Find Examples section
    match = re.search(
        r"Examples?:(.*?)(?:$|(?:\n\s*\n)|\Z)", 
        docstring, 
        re.DOTALL | re.IGNORECASE
    )
    
    if not match:
        return []
    
    examples_text = match.group(1).strip()
    
    # Parse doctest-style examples
    doctest_examples = re.findall(
        r">>>(.+?)\n(.+?)(?=\n\s*>>>|\n\s*\n|\Z)", 
        examples_text, 
        re.DOTALL
    )
    
    for input_code, output_code in doctest_examples:
        try:
            input_dict = _parse_function_call(input_code.strip())
            output_val = _parse_literal(output_code.strip())
            
            if input_dict is not None:
                examples.append(ToolExample(
                    input=input_dict,
                    output=output_val
                ))
        except Exception as e:
            logger.debug(f"Failed to parse example from docstring: {e}")
    
    return examples


def _parse_function_call(code: str) -> Optional[Dict[str, Any]]:
    """Parse function call like 'func(x=1, y=2)' into {'x': 1, 'y': 2}"""
    func_match = re.match(r"[a-zA-Z0-9_]+\((.*)\)", code)
    if not func_match:
        return None
    
    params_str = func_match.group(1).strip()
    if not params_str:
        return {}
    
    params = {}
    # Simple parsing for key=value pairs
    kwarg_matches = re.findall(r"(\w+)\s*=\s*([^,]+)", params_str)
    
    for key, value_str in kwarg_matches:
        try:
            params[key.strip()] = ast.literal_eval(value_str.strip())
        except (ValueError, SyntaxError):
            # If literal_eval fails, store as string
            params[key.strip()] = value_str.strip().strip('"\'')
    
    return params


def _parse_literal(code: str) -> Any:
    """Parse a literal value from string"""
    try:
        return ast.literal_eval(code)
    except (ValueError, SyntaxError):
        return code  # Return as string if parsing fails


# === Main Decorator ===

def tool(
    func: Optional[Callable] = None,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    agent: Optional[str] = None,
    tags: Optional[List[str]] = None,
    group: Optional[str] = None,
    icon: Optional[str] = None,
    examples: Optional[List[ToolExample]] = None,
    retry_config: Optional[Any] = None,
    inject_context_on_error: bool = False
) -> Callable:
    """
    Decorator to create a Tool from a function.
    
    This decorator creates a Tool instance that can be registered with agents.
    The Tool class handles all schema generation and OpenAI compatibility.

    Args:
        func: Function to decorate (when used without parentheses)
        name: Tool name (defaults to function name)
        description: Tool description (defaults to first line of docstring)
        agent: Target agent name (optional, for future use)
        tags: Tags for categorization
        group: Group for organization
        icon: Icon for UI display
        examples: Usage examples
    
    Returns:
        The original function with a ._tool attribute containing the Tool instance
    """
    
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        # Extract information from function
        func_name = name or func.__name__
        docstring = inspect.getdoc(func) or ""
        
        # Get description from docstring first line or parameter
        if description:
            func_description = description
        elif docstring:
            func_description = docstring.split('\n')[0].strip()
        else:
            func_description = f"Tool: {func_name}"
        
        # Extract parameter descriptions and examples from docstring
        param_descriptions = extract_param_descriptions(docstring)
        docstring_examples = extract_examples_from_docstring(docstring)
        
        # Use provided examples or docstring examples
        tool_examples = examples or docstring_examples
        
        # Create the Tool instance - it will handle schema generation internally
        tool_instance = Tool(
            name=func_name,
            description=func_description,
            func=func,
            tags=tags or [],
            group=group,
            icon=icon,
            examples=[ex.model_dump() if hasattr(ex, 'model_dump') else ex for ex in tool_examples],
            param_descriptions=param_descriptions
        )
        
        # Store tool instance and agent target on function for easy access
        func._tool = tool_instance  # type: ignore
        func._target_agent = agent  # type: ignore
        func._retry_config = retry_config  # type: ignore
        func._inject_context_on_error = inject_context_on_error  # type: ignore
        
        # Add convenience methods
        def get() -> Tool:
            """Get the Tool instance from this function."""
            return tool_instance
        
        def register_with_agent(agent) -> None:
            """Register this tool with an agent."""
            tool_instance.register_with_agent(agent)
        
        func.get = get  # type: ignore
        func.register_with_agent = register_with_agent  # type: ignore
        
        logger.debug(f"Created tool '{func_name}' with Tool class")
        
        return func

    # Handle both @tool and @tool() syntax
    if func is None:
        # Called with parentheses: @tool() or @tool(name="...")
        return decorator
    else:
        # Called without parentheses: @tool
        return decorator(func)


# === Convenience Functions ===

def get_tool_from_function(func: Callable) -> Optional[Tool]:
    """Get the Tool instance from a decorated function."""
    return getattr(func, '_tool', None)


def register_tool_with_agent(func: Callable, agent) -> None:
    """Register a decorated function's tool with an agent."""
    tool_instance = get_tool_from_function(func)
    if tool_instance:
        tool_instance.register_with_agent(agent)
    else:
        raise ValueError(f"Function '{func.__name__}' is not a decorated tool. Use @tool decorator first.")


def register_tool_with_agents(func: Callable, agents: List) -> None:
    """Register a decorated function's tool with multiple agents."""
    tool_instance = get_tool_from_function(func)
    if tool_instance:
        tool_instance.register_with_agents(agents)
    else:
        raise ValueError(f"Function '{func.__name__}' is not a decorated tool. Use @tool decorator first.") 