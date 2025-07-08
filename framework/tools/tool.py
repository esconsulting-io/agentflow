"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, and OpenAI integration.
"""

import json
import inspect
from typing import Any, Dict, List, Optional, Callable, AsyncIterator, Type, get_type_hints

from pydantic import BaseModel, Field, create_model

from ..models.executable import Executable, Event, ExecutionContext
from ..models.enums import ExecutionType
from ..streaming.enhanced_logger import get_logger

logger = get_logger()


class Tool(Executable):
    """
    Tool class that wraps functions for execution with schema generation and OpenAI integration.
    
    This class provides tool-specific functionality:
    - Function wrapping and execution
    - Schema generation from function signatures
    - OpenAI function calling format
    - Tool registration with agents
    - Parameter validation and parsing
    """
    
    # Default icon for all tools
    _default_icon = "beaker"
    
    def __init__(
        self,
        name: str,
        description: str,
        func: Callable[..., Any],
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
        **kwargs
    ):
        """
        Initialize a Tool with a function to wrap.
        
        Args:
            name: Tool name
            description: Tool description  
            func: Function to wrap (sync or async)
            tags: Tags for categorization
            group: Group for organization
            examples: Usage examples
            param_descriptions: Parameter descriptions for schema generation
            **kwargs: Additional arguments passed to Executable
        """
        # Initialize Executable with shared functionality
        super().__init__(
            name=name,
            description=description,
            **kwargs
        )
        
        # Tool-specific attributes
        self.func = func
        self.tags = tags or []
        self.group = group
        self.examples = examples or []
        self.param_descriptions = param_descriptions or {}
        
        # Validate function
        if self.func is None:
            raise ValueError("Tool requires a function")
        
        # Analyze function
        self._is_async = inspect.iscoroutinefunction(self.func)
        
        # Generate schema from function signature
        self.args_schema = self._generate_schema_from_signature()
    
    def _generate_schema_from_signature(self) -> Optional[Type]:
        """
        Generate a Pydantic schema from function signature and type hints.
        
        This is tool-specific functionality for converting function signatures
        into structured schemas that can be used by LLMs.
        """
        if not self.func:
            return None
            
        try:
            sig = inspect.signature(self.func)
            type_hints = get_type_hints(self.func)
            
            fields = {}
            
            for param_name, param in sig.parameters.items():
                if param_name in ('self', 'cls'):
                    continue
                
                # Get type annotation
                param_type = type_hints.get(param_name, Any)
                
                # Handle default values
                if param.default == param.empty:
                    # Required parameter
                    field_info = Field(description=self.param_descriptions.get(param_name, ""))
                else:
                    # Optional parameter with default
                    field_info = Field(
                        default=param.default,
                        description=self.param_descriptions.get(param_name, "")
                    )
                
                fields[param_name] = (param_type, field_info)
            
            # Create the model
            model_name = f"{self.func.__name__}Schema"
            return create_model(model_name, **fields)
        
        except Exception as e:
            logger.warning(f"Failed to generate schema for tool '{self.name}' function '{self.func.__name__}': {e}")
            return None
    
    def get_examples(self) -> List[Dict[str, Any]]:
        """Return examples of using this tool."""
        return self.examples
    
    def get_tool_definition(self) -> Dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.
        
        This is tool-specific functionality for OpenAI integration.
        """
        try:
            # Convert Pydantic schema to OpenAI format
            if self.args_schema:
                schema_dict = self.args_schema.model_json_schema()
                # Clean up the schema for OpenAI
                properties = schema_dict.get("properties", {})
                required = schema_dict.get("required", [])
                
                # Remove Pydantic-specific fields
                for prop_name, prop_def in properties.items():
                    prop_def.pop("title", None)
                
                parameters = {
                    "type": "object",
                    "properties": properties,
                    "required": required
                }
            else:
                parameters = {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": parameters
                }
            }
        except Exception as e:
            logger.warning(f"Failed to generate tool definition for tool '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "required": []
                    }
                }
            }
    
    @property
    def input_schema_openai(self) -> Dict[str, Any]:
        """Get OpenAI schema for compatibility."""
        tool_def = self.get_tool_definition()
        return tool_def["function"]["parameters"]
    
    def register_with_agent(self, agent) -> None:
        """Register this tool with an agent."""
        if hasattr(agent, 'register_tool'):
            agent.register_tool(self)
        elif hasattr(agent, 'register_executable'):
            agent.register_executable(self)
        else:
            raise ValueError(f"Agent does not support tool registration")
    
    def register_with_agents(self, agents: List) -> None:
        """Register this tool with multiple agents."""
        for agent in agents:
            self.register_with_agent(agent)
    
    @property
    def role(self) -> ExecutionType:
        """Tools have TOOL role."""
        return ExecutionType.TOOL
    
    async def _do(self, input: str, context: ExecutionContext) -> AsyncIterator[Event]:
        """
        Execute the wrapped function using Executable protocol.
        
        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            
        Yields:
            Event.delta with progress updates and final result
        """
        # Parse input
        if isinstance(input, str):
            try:
                args = json.loads(input)
            except json.JSONDecodeError as e:
                logger.debug(f"Tool '{self.name}' received non-JSON string input, treating as plain text: {e}")
                args = {"input": input}
        elif isinstance(input, dict):
            args = input
        else:
            logger.debug(f"Tool '{self.name}' received non-dict input, wrapping in input field")
            args = {"input": input}
        
        # Check function signature to see if it accepts parameters
        sig = inspect.signature(self.func)
        params = [p for p in sig.parameters.values() if p.name not in ('self', 'cls')]
        
        # Execute function
        try:
            if self._is_async:
                if len(params) == 0:
                    # Function takes no parameters
                    result = await self.func()
                else:
                    # Function takes parameters
                    result = await self.func(**args)
            else:
                if len(params) == 0:
                    # Function takes no parameters
                    result = self.func()
                else:
                    # Function takes parameters
                    result = self.func(**args)
        except Exception as e:
            logger.error(f"Tool '{self.name}' execution failed: {e}")
            # Re-raise the exception to let the caller handle it
            raise
        
        # Emit result
        yield Event.delta(
            call_id=context.call_id,
            content=result,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata
        )


# Backward compatibility alias
BaseTool = Tool
