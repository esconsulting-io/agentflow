# """
# agent-server/framework/decorators.py

# This module provides the core decorators for defining and registering agents and tools
# within the framework. It uses a deferred registration pattern, where decorators
# collect metadata, and a central bootstrap process later instantiates and links
# the components.

# Key Decorators:
# - @tool:
#   - Registers a function as a tool, making it available to agents.
#   - Automatically generates a Pydantic schema and OpenAI-compatible schema from
#     type hints and docstrings (supporting Google, NumPy, and reST styles).
#   - Handles deferred registration to a specified agent (or MasterAgent by default).
#   - Manages tool-specific retry configuration and error handling.

# - @agent:
#   - Configures a class inheriting from BaseAgent with its core identity and
#     capabilities (name, description, system prompt, LLM settings, etc.).
#   - Enables/disables advanced features like Planning, Thinking, and Reflection.
#   - The configuration is stored on the class and merged with instantiation
#     arguments, allowing for default settings with runtime overrides.

# - @register_agent:
#   - Designates an @agent-decorated class as a sub-agent.
#   - Registers the sub-agent as a callable tool for a specified master agent,
#     enabling hierarchical agent structures.
#   - Dynamically creates a tool wrapper that handles context and stream handler
#     inheritance from the calling (master) agent to the sub-agent.

# - @track_call / @end_call_tracking:
#   - Utility decorators for call lifecycle tracking, used internally for
#     monitoring and logging the execution flow of agent methods.

# This declarative approach simplifies agent and tool definition, keeping the
# configuration close to the implementation while decoupling it from the
# instantiation and registration process.
# """

# import ast
# import asyncio
# import inspect
# import re
# import threading
# from collections.abc import Callable, AsyncGenerator
# from dataclasses import dataclass, field
# from enum import Enum
# from functools import wraps
# from typing import TYPE_CHECKING, Any, Union, get_type_hints, Optional, Dict, List, Type, Tuple, get_origin, get_args, Literal

# from pydantic import BaseModel, Field, ValidationError, create_model

# # Use TYPE_CHECKING to avoid circular import issues with type hints
# if TYPE_CHECKING:
#     from ..agents.base_agent import BaseAgent

# from ..registry import deferred_agent_registrations, deferred_tool_registrations
# from framework.models.enums import RetryStrategy, ExecutionType
# from core.config import DEFAULT_AGENT_LLM_CONFIG
# from framework.streaming.enhanced_logger import get_logger

# # Import for documentation injection
# from ..documentation import extract_documentation_link, get_documentation_content
# from config.error_handling import ToolError

# logger = get_logger()

# # === Simple Models ===
# class ToolExample(BaseModel):
#     """Example for a tool."""
#     input: Dict[str, Any]
#     output: Any
#     description: Optional[str] = None

# class RetryConfig(BaseModel):
#     """Configuration for retry behavior."""
#     strategy: RetryStrategy = RetryStrategy.NONE
#     max_retries: int = 3
#     delay: float = 1.0
#     backoff_factor: float = 2.0
#     retry_on_exceptions: Optional[List[Type[Exception]]] = None
#     max_retry_time: Optional[float] = None

# # === Exceptions ===
# class DecoratorError(Exception):
#     """Base exception for decorator-related errors."""
#     pass

# class InvalidToolDefinitionError(DecoratorError):
#     """Exception raised for invalid tool definitions."""
#     def __init__(self, tool_name: str, message: str):
#         super().__init__(f"Invalid tool definition for '{tool_name}': {message}")
#         self.tool_name = tool_name

# class InvalidAgentDefinitionError(DecoratorError):
#     """Exception raised for invalid agent definitions."""
#     def __init__(self, agent_name: str, message: str):
#         super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
#         self.agent_name = agent_name

# @dataclass
# class ToolMetadata:
#     """Clean, focused tool metadata for schema generation."""
#     agent: list[str] = field(default_factory=list)
#     name: str = ""
#     description: str = ""
#     args_schema: Optional[Type[BaseModel]] = None
#     tags: Optional[List[str]] = None
#     group: Optional[str] = None
#     icon: Optional[str] = None
    
#     # Auto-detected fields (set by framework)
#     execution_type: ExecutionType = ExecutionType.TOOL  # Auto-detected: TOOL or SUB_AGENT
#     streams_content: bool = False                       # Auto-detected from function signature
    
#     # Retry configuration
#     max_retries: Optional[int] = 3
#     retry_strategy: Optional[RetryStrategy] = RetryStrategy.NONE
#     retry_delay: Optional[float] = None
#     backoff_factor: Optional[float] = None
#     retry_on_exceptions: Optional[List[Type[Exception]]] = None
#     max_retry_time: Optional[float] = None
    
#     # Enhanced schema generation
#     examples: Optional[List[ToolExample]] = None
#     param_descriptions: Dict[str, str] = field(default_factory=dict)
#     inject_context_on_error: bool = False

#     def validate(self):
#         if not self.name:
#             raise ValueError("Tool name cannot be empty.")
#         if not self.description:
#             logger.warning(f"Tool '{self.name}' has an empty description.")


# def extract_examples_from_docstring(docstring: str) -> list[ToolExample]:
#     """
#     Extract examples from a docstring and attempt to parse into ToolExample objects.
#     Looks for sections marked with "Examples:" and parses doctest-like format.
#     """
#     if not docstring:
#         return []
    
#     parsed_examples: list[ToolExample] = []
#     # Find the Examples section
#     match = re.search(
#         r"Examples?:(.*?)(?:$|(?:\\n\\s*\\n)|\\Z)", docstring, re.DOTALL | re.IGNORECASE
#     )
#     if not match:
#         return []
    
#     examples_text = match.group(1).strip()
#     doctest_examples = re.findall(
#         r">>>(.+?)\n(.+?)(?=\n\s*>>>|\n\s*\n|\Z)", examples_text, re.DOTALL
#     )
    
#     for input_code, output_code in doctest_examples:
#         input_dict = None
#         output_val = None
#         try:
#             input_code = input_code.strip()
#             func_match = re.match(r"[a-zA-Z0-9_]+\((.*)\)", input_code)
#             if func_match:
#                 params_str = func_match.group(1).strip()
#                 params = {}
#                 kwarg_matches = re.findall(
#                     r"(\w+)\s*=\s*(\'.*?\'|\".*?\"|\[.*?\]|\{.*?\}|[^,]+)", params_str
#                 )
#                 for key, value_str in kwarg_matches:
#                     key = key.strip(); value_str = value_str.strip()
#                     try: params[key] = ast.literal_eval(value_str)
#                     except (ValueError, SyntaxError) as e: logger.warning(f"Could not parse example param value '{value_str}' for key '{key}' in '{input_code}': {e}"); continue
#                 input_dict = params
#             else:
#                 try:
#                     parsed_literal = ast.literal_eval(input_code)
#                     if isinstance(parsed_literal, dict): input_dict = parsed_literal
#                     else: logger.warning(f"Docstring example input '{input_code}' is not a function call or dictionary literal."); continue
#                 except (ValueError, SyntaxError): logger.warning(f"Could not parse docstring example input: '{input_code}'"); continue
#             if output_code:
#                 output_code = output_code.strip()
#                 try: output_val = ast.literal_eval(output_code)
#                 except (ValueError, SyntaxError) as e: logger.warning(f"Could not parse example output value '{output_code}': {e}"); output_val = f"Error: Could not parse output ({e})"
#             if input_dict is not None:
#                 try: parsed_examples.append(ToolExample(input=input_dict, output=output_val, description=None))
#                 except ValidationError as e: logger.warning(f"Failed validation creating ToolExample from docstring ({input_dict=}, {output_val=}): {e}")
#         except Exception as e: logger.warning(f"Failed to process example block: Input='{input_code}', Output='{output_code}'. Error: {e}", exc_info=False)
#     return parsed_examples

# def extract_param_descriptions(docstring: str) -> dict[str, str]:
#     """
#     Extract parameter descriptions from a docstring.
    
#     Supports several docstring formats including Google style, NumPy style, and reST.
#     """
    
#     if not docstring: return {}
#     param_descriptions = {}
#     args_match = re.search(r"Args:(.*?)(?:$|(?:\n\s*\n)|\Z|Returns:|\n\s*Yields:|\n\s*Raises:)", docstring, re.DOTALL)
#     if args_match:
#         args_text = args_match.group(1)
#         param_matches = re.findall(r"^\s*(\w+)(?:\s*\(.+?\))?:\s*(.*?)(?=\n\s*\w+(?:\s*\(.+?\))?:|\Z)", args_text, re.DOTALL | re.MULTILINE)
#         for param_name, description in param_matches: param_descriptions[param_name] = " ".join(description.strip().split())
#         if param_descriptions: return param_descriptions
#     rest_matches = re.findall(r":param\s+(\w+):(.*?)(?=$|(?:\n\s*:param)|\n\s*:type|\n\s*:return|\n\s*:raises|\n\s*:rtype)", docstring, re.DOTALL)
#     if rest_matches:
#         for param_name, description in rest_matches: param_descriptions[param_name] = " ".join(description.strip().split())
#         if param_descriptions: return param_descriptions
#     np_match = re.search(r"Parameters\n-+\n(.*?)(?:\n\n|\Z|Returns\n-+|Other Parameters\n-+|Raises\n-+|See Also\n-+|Notes\n-+|Examples\n-+)", docstring, re.DOTALL)
#     if np_match:
#         params_text = np_match.group(1).strip()
#         param_blocks = re.split(r"\n(?=\w)", params_text)
#         for block in param_blocks:
#             block = block.strip()
#             if not block: continue
#             param_header_match = re.match(r"(\w+)(?:\s*:\s*.*)?", block)
#             if param_header_match:
#                 param_name = param_header_match.group(1)
#                 description = block[len(param_name) :].split(":", 1)[-1].strip()
#                 param_descriptions[param_name] = " ".join(description.split())
#     return param_descriptions


# def extract_rich_type_information(param_type: Any, param_name: str) -> Dict[str, Any]:
#     """
#     Extract rich information from type hints for enhanced LLM guidance.
    
#     Args:
#         param_type: The type annotation from function signature
#         param_name: Name of the parameter for context
        
#     Returns:
#         Dict with rich type information including constraints, enums, descriptions
#     """
#     info = {
#         "base_type": "string",  # Default fallback
#         "constraints": {},
#         "enum_values": [],
#         "format_hints": [],
#         "python_type": str(param_type)
#     }
    
#     # Handle typing module types
#     origin = get_origin(param_type)
#     args = get_args(param_type)
    
#     # Basic type mapping
#     if param_type in (str, int, float, bool):
#         type_map = {str: "string", int: "integer", float: "number", bool: "boolean"}
#         info["base_type"] = type_map[param_type]
        
#     # Handle Optional[T] or Union[T, None]  
#     elif origin is Union:
#         non_none_types = [arg for arg in args if arg is not type(None)]
#         if len(non_none_types) == 1:
#             # This is Optional[T]
#             info.update(extract_rich_type_information(non_none_types[0], param_name))
#             info["constraints"]["nullable"] = True
#             info["format_hints"].append("Optional parameter")
#         else:
#             # Multiple types union
#             info["base_type"] = "string"  # Fallback for complex unions
#             info["format_hints"].append(f"Union of: {[str(t) for t in non_none_types]}")
            
#     # Handle Literal types (enum-like)
#     elif origin is Literal:
#         info["base_type"] = "string"
#         info["enum_values"] = list(args)
#         info["constraints"]["enum"] = list(args)
#         info["format_hints"].append(f"Must be one of: {', '.join(map(str, args))}")
        
#     # Handle List types
#     elif origin is list:
#         info["base_type"] = "array"
#         if args:
#             item_info = extract_rich_type_information(args[0], f"{param_name}_item")
#             info["items"] = {
#                 "type": item_info["base_type"],
#                 **item_info["constraints"]
#             }
#             if item_info["enum_values"]:
#                 info["items"]["enum"] = item_info["enum_values"]
                
#     # Handle Dict types  
#     elif origin is dict:
#         info["base_type"] = "object"
#         if len(args) >= 2:
#             value_info = extract_rich_type_information(args[1], f"{param_name}_value")
#             info["additionalProperties"] = {
#                 "type": value_info["base_type"],
#                 **value_info["constraints"]
#             }
            
#     # Handle Enum types
#     elif inspect.isclass(param_type) and issubclass(param_type, Enum):
#         info["base_type"] = "string"
#         info["enum_values"] = [e.value for e in param_type]
#         info["constraints"]["enum"] = info["enum_values"]
#         info["format_hints"].append(f"Enum values: {', '.join(info['enum_values'])}")
        
#     # Special handling for common string patterns
#     elif param_type is str:
#         info["base_type"] = "string"
#         # Add format hints based on parameter name
#         if "email" in param_name.lower():
#             info["constraints"]["format"] = "email"
#             info["format_hints"].append("Should be a valid email address")
#         elif "url" in param_name.lower():
#             info["constraints"]["format"] = "uri"
#             info["format_hints"].append("Should be a valid URL")
#         elif "date" in param_name.lower():
#             info["format_hints"].append("Date format (ISO 8601 recommended)")
#         elif "id" in param_name.lower():
#             info["format_hints"].append("Unique identifier")
            
#     return info


# def create_enhanced_openai_schema(
#     func: Callable,
#     func_name: str, 
#     param_descriptions: Dict[str, str]
# ) -> Dict[str, Any]:
#     """
#     Create an OpenAI-compatible schema with maximum information extraction.
    
#     Args:
#         func: Function to generate schema for
#         func_name: Name of the function
#         param_descriptions: Parameter descriptions from docstring
        
#     Returns:
#         Rich OpenAI function schema with enhanced parameter information
#     """
#     sig = inspect.signature(func)
    
#     try:
#         type_hints = get_type_hints(func)
#     except Exception as e:
#         logger.warning(f"Could not resolve type hints for {func_name}: {e}")
#         type_hints = {}
    
#     # Build OpenAI schema properties
#     properties = {}
#     required = []
    
#     for param_name, param in sig.parameters.items():
#         if param_name in ("self", "cls"):
#             continue
            
#         param_type = type_hints.get(param_name, param.annotation)
#         if param_type is inspect.Parameter.empty:
#             param_type = Any
            
#         # Extract rich type information
#         type_info = extract_rich_type_information(param_type, param_name)
        
#         # Handle default values
#         default_info = {}
#         if param.default is not inspect.Parameter.empty:
#             default_info = {
#                 "has_default": True,
#                 "default_value": param.default,
#                 "default_description": f"Defaults to {param.default}"
#             }
            
#             # Add context about default values
#             if isinstance(param.default, str):
#                 default_info["default_description"] += f" (string: '{param.default}')"
#             elif isinstance(param.default, (int, float)):
#                 default_info["default_description"] += f" (number: {param.default})"
#             elif param.default is None:
#                 default_info["default_description"] = "Optional parameter (defaults to None)"
#         else:
#             default_info = {
#                 "has_default": False,
#                 "default_description": "Required parameter"
#             }
        
#         # Build comprehensive description
#         base_description = param_descriptions.get(param_name, "")
#         description_parts = []
#         if base_description:
#             description_parts.append(base_description)
            
#         # Add type constraints and hints
#         if type_info["format_hints"]:
#             description_parts.extend(type_info["format_hints"])
            
#         # Add default information
#         if default_info["default_description"]:
#             description_parts.append(default_info["default_description"])
            
#         # Combine into rich description
#         full_description = ". ".join(description_parts) if description_parts else ""
        
#         # Build property schema
#         prop_schema = {
#             "type": type_info["base_type"],
#             "description": full_description
#         }
        
#         # Add constraints
#         prop_schema.update(type_info["constraints"])
        
#         # Add enum values if present
#         if type_info["enum_values"]:
#             prop_schema["enum"] = type_info["enum_values"]
            
#         # Add array item information
#         if "items" in type_info:
#             prop_schema["items"] = type_info["items"]
            
#         # Add object property information
#         if "additionalProperties" in type_info:
#             prop_schema["additionalProperties"] = type_info["additionalProperties"]
            
#         properties[param_name] = prop_schema
        
#         # Track required parameters
#         if not default_info["has_default"]:
#             required.append(param_name)
    
#     # Build final schema
#     schema = {
#         "type": "object",
#         "properties": properties
#     }
    
#     if required:
#         schema["required"] = required
        
#     return schema


# def _generate_enhanced_pydantic_model_from_signature(
#     func: Callable[..., Any], func_name: str, param_descriptions: dict[str, str]
# ) -> type[BaseModel]:
#     """
#     Enhanced version that creates Pydantic model with rich OpenAI schema information.
#     Uses the enhanced schema generation for better LLM guidance.
#     """
#     # Generate the enhanced OpenAI schema first
#     enhanced_schema = create_enhanced_openai_schema(func, func_name, param_descriptions)
    
#     # Convert back to Pydantic model fields format  
#     sig = inspect.signature(func)
#     fields = {}
    
#     try: 
#         type_hints = get_type_hints(func)
#     except Exception as e: 
#         logger.warning(f"Could not resolve type hints for {func_name}: {e}. Falling back to signature.")
#         type_hints = {p.name: p.annotation for p in sig.parameters.values()}
        
#     for name, param in sig.parameters.items():
#         if name in ("self", "cls"): 
#             continue
        
#         # Skip **kwargs parameters - they're for framework context injection
#         if param.kind == inspect.Parameter.VAR_KEYWORD:
#             continue
            
#         param_type = type_hints.get(name, Any)
#         if param_type is inspect.Parameter.empty or param_type is inspect.Signature.empty: 
#             param_type = Any
#             logger.warning(f"Missing type hint for parameter '{name}' in tool '{func_name}'. Defaulting to Any.")
            
#         if isinstance(param_type, str): 
#             logger.debug(f"Parameter '{name}' in tool '{func_name}' has string annotation '{param_type}'. Pydantic will attempt resolution.")
            
#         default_value = param.default
        
#         # Use enhanced description from our schema generation
#         enhanced_description = enhanced_schema["properties"].get(name, {}).get("description", "")
        
#         if default_value is inspect.Parameter.empty: 
#             fields[name] = (param_type, Field(..., description=enhanced_description))
#         else: 
#             fields[name] = (param_type, Field(default=default_value, description=enhanced_description))
    
#     safe_model_name = re.sub(r"\W|^(?=\d)", "_", f"{func_name.capitalize()}InputModel")
#     if not safe_model_name[0].isalpha() and safe_model_name[0] != "_": 
#         safe_model_name = "_" + safe_model_name
        
#     dynamic_model = create_model(safe_model_name, **fields)
    
#     # Store the enhanced schema on the model for later use
#     dynamic_model.__enhanced_openai_schema__ = enhanced_schema  # type: ignore
    
#     return dynamic_model





# class ToolRegistrationBuilder:
#     def __init__(self, func: Callable[..., Any]):
#         self.func = func
#         self.metadata = ToolMetadata()
#         self._docstring_parsed = False

#         # Initial population from func and docstring
#         self.metadata.name = func.__name__
#         docstring = inspect.getdoc(self.func) or ""
#         self.metadata.description = docstring.split("\n\n", 1)[0].strip() or f"Tool '{self.metadata.name}'"
        
#         # Initialize potentially complex fields to empty or None
#         self.metadata.param_descriptions = {}
#         self.metadata.examples = []
#         self.metadata.agent = []


#     def _ensure_docstring_parsed(self):
#         if not self._docstring_parsed:
#             docstring = inspect.getdoc(self.func) or ""
#             self.metadata.param_descriptions = extract_param_descriptions(docstring)
#             # Only extract examples from docstring if not already set by with_examples
#             if self.metadata.examples is None or not self.metadata.examples:
#                  self.metadata.examples = extract_examples_from_docstring(docstring)
#             self._docstring_parsed = True

#     def with_name(self, name: Optional[str]):
#         if name: self.metadata.name = name
#         return self

#     def with_description(self, description: Optional[str]):
#         if description: self.metadata.description = description
#         else: self._ensure_docstring_parsed() # Ensure description from docstring if not provided
#         return self

#     def with_schema(self, args_schema: Optional[Type[BaseModel]]):
#         self.metadata.args_schema = args_schema
#         return self

#     def with_retry_config(self, retry_config: Optional[RetryConfig]):
#         if retry_config:
#             self.metadata.max_retries = retry_config.max_retries if retry_config.strategy != RetryStrategy.NONE else None
#             self.metadata.retry_strategy = retry_config.strategy
#             self.metadata.retry_delay = retry_config.delay
#             self.metadata.backoff_factor = retry_config.backoff_factor
#             self.metadata.retry_on_exceptions = retry_config.retry_on_exceptions
#             self.metadata.max_retry_time = retry_config.max_retry_time
#         return self

#     def with_examples(self, examples: Optional[List[ToolExample]]):
#         if examples:
#             self.metadata.examples = examples
#         else: # If examples explicitly passed as None or empty, ensure docstring is parsed
#             self._ensure_docstring_parsed()
#         return self
        
#     def with_target_agent(self, agent_name: Optional[str]):
#         self.metadata.agent = [agent_name or "MasterAgent"]
#         return self

#     def _generate_schema_if_needed(self) -> None:
#         if self.metadata.args_schema is None:
#             self._ensure_docstring_parsed()  # Ensure param_descriptions are available
#             # Use enhanced schema generation for better LLM guidance
#             self.metadata.args_schema = _generate_enhanced_pydantic_model_from_signature(
#                 self.func,
#                 self.metadata.name,
#                 self.metadata.param_descriptions
#             )

#     def build(self) -> Dict[str, Any]:
#         self._ensure_docstring_parsed() # Ensure all docstring extractions happened
#         self._generate_schema_if_needed()
        
#         # self.metadata.validate() # Assuming a basic validate method exists or can be added

#         return {
#             "registration_type": "standard_tool",
#             "func": self.func,
#             "name": self.metadata.name,
#             "description": self.metadata.description,
#             "args_schema": self.metadata.args_schema,
#             "tags": self.metadata.tags,
#             "group": self.metadata.group,
#             "icon": self.metadata.icon,
#             "callable_type": self.metadata.execution_type,
#             "streams_content": self.metadata.streams_content,
#             "max_retries": self.metadata.max_retries,
#             "retry_strategy": self.metadata.retry_strategy,
#             "retry_delay": self.metadata.retry_delay,
#             "backoff_factor": self.metadata.backoff_factor,
#             "retry_on_exceptions": self.metadata.retry_on_exceptions,
#             "max_retry_time": self.metadata.max_retry_time,
#             "examples": self.metadata.examples,
#             "param_descriptions": self.metadata.param_descriptions,
#             "inject_context_on_error": self.metadata.inject_context_on_error,
#             "target_agent_name": self.metadata.agent[0] if self.metadata.agent else "MasterAgent",
#         }

# class DeferredRegistryManager:
#     def __init__(self):
#         self._lock = threading.Lock()
#         # deferred_registrations is imported from .registry and is the actual list
#         self._registrations: List[Dict[str, Any]] = deferred_tool_registrations 
    
#     def add_registration(self, registration: Dict[str, Any]) -> None:
#         with self._lock:
#             self._registrations.append(registration)
    
#     def get_registrations(self) -> List[Dict[str, Any]]:
#         with self._lock:
#             return list(self._registrations) # Return a copy

# registry_manager = DeferredRegistryManager()


# def tool(
#     agent: Optional[str] = None,
#     name: Optional[str] = None,
#     description: Optional[str] = None,
#     args_schema: Optional[Type[BaseModel]] = None,
#     tags: Optional[List[str]] = None,
#     group: Optional[str] = None,
#     icon: Optional[str] = None,
#     retry_config: Optional[RetryConfig] = None,
#     examples: Optional[List[ToolExample]] = None,
#     inject_context_on_error: bool = False,
# ) -> Callable:
#     """
#     Decorator factory to register a function as a callable tool for agents.
#     """
#     if retry_config is None: # Ensure retry_config is always an object
#         retry_config = RetryConfig()

#     def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
#         # Check for both coroutine functions AND async generator functions
#         if not (asyncio.iscoroutinefunction(func) or inspect.isasyncgenfunction(func)):
#             logger.warning(
#                 f"Tool function '{func.__name__}' is not async. "
#                 f"Consider making it async for better performance."
#             )
        
#         try:
#             builder = (
#                 ToolRegistrationBuilder(func)
#                 .with_name(name)
#                 .with_description(description)
#                 .with_schema(args_schema)
#                 .with_retry_config(retry_config)
#                 .with_examples(examples)
#                 .with_target_agent(agent)
#             )
            
#             # Set additional fields directly on metadata
#             if tags: builder.metadata.tags = tags
#             if group: builder.metadata.group = group
#             if icon: builder.metadata.icon = icon
            
#             # Auto-detect streaming
#             builder.metadata.streams_content = _detect_streaming_from_signature(func)
            
#             # Auto-detect execution type (tool vs sub_agent)
#             builder.metadata.execution_type = ExecutionType.TOOL  # Default, will be overridden for sub-agents
            
#             registration = builder.build()
#             deferred_tool_registrations.append(registration)
            
#             @wraps(func)
#             def wrapper(*args, **kwargs):
#                 try:
#                     # logger.debug(f"Executing tool '{registration['name']}' via wrapper") # Redundant if BaseTool logs
#                     # Handle different function types properly
#                     if inspect.isasyncgenfunction(func):
#                         # For async generator functions, call directly and return the generator
#                         # DO NOT await - we want to return the async generator object
#                         return func(*args, **kwargs)
#                     elif asyncio.iscoroutinefunction(func):
#                         # For regular async functions, we need to return a coroutine
#                         async def async_wrapper():
#                             return await func(*args, **kwargs)
#                         return async_wrapper()
#                     else:
#                         # For sync functions, we need to return a coroutine that runs in executor
#                         async def sync_wrapper():
#                             loop = asyncio.get_running_loop()
#                             return await loop.run_in_executor(None, lambda: func(*args, **kwargs))
#                         return sync_wrapper()
#                 except Exception as e:
#                     # For async generator functions, we need to return an async generator that yields the error
#                     if inspect.isasyncgenfunction(func):
#                         async def error_generator():
#                             # Check if we should inject documentation content into the error
#                             logger.debug(f"Tool '{registration['name']}' raised exception: {type(e).__name__}: {e}")
#                             logger.debug(f"inject_context_on_error = {inject_context_on_error}")
                            
#                             if inject_context_on_error:
#                                 # Extract documentation link from the original function's docstring
#                                 if func.__doc__:
#                                     doc_content = None
#                                     try:
#                                         logger.debug(f"Extracting documentation link from docstring for tool '{registration['name']}'")
#                                         doc_link = extract_documentation_link(func.__doc__)
#                                         logger.debug(f"Found documentation link: {doc_link}")
#                                         if doc_link:
#                                             doc_content = await get_documentation_content(doc_link)
#                                             logger.debug(f"Retrieved documentation content: {doc_content[:100] if doc_content else None}...")
#                                     except Exception as doc_error:
#                                         # Don't let documentation extraction errors break the original error
#                                         logger.warning(f"Failed to inject documentation for tool '{registration['name']}': {doc_error}")
                                        
#                                     # Now handle the error wrapping outside the documentation extraction try-catch
#                                     if doc_content:
#                                         # If it's already a ToolError, enhance it with documentation
#                                         if isinstance(e, ToolError) and not hasattr(e, 'documentation_content'):
#                                             logger.debug("Enhancing existing ToolError with documentation")
#                                             # Create a new ToolError with documentation content
#                                             new_error = type(e)(
#                                                 message=e.message,
#                                                 tool_name=e.tool_name,
#                                                 details=e.details,
#                                                 is_retryable=e.is_retryable,
#                                                 error_type=e.error_type,
#                                                 inputs=getattr(e, 'inputs', None),
#                                                 documentation_content=doc_content
#                                             )
#                                             # Copy any additional attributes
#                                             for attr in dir(e):
#                                                 if not attr.startswith('_') and attr not in ['message', 'tool_name', 'details', 'is_retryable', 'error_type', 'inputs', 'documentation_content']:
#                                                     if hasattr(e, attr) and not hasattr(new_error, attr):
#                                                         setattr(new_error, attr, getattr(e, attr))
#                                             raise new_error from e
#                                         # If it's not a ToolError, wrap it in one with documentation
#                                         elif not isinstance(e, ToolError):
#                                             logger.debug("Wrapping exception in ToolError with documentation")
                                            
#                                             # Create ToolError with documentation
#                                             tool_error = ToolError(
#                                                 message=str(e),
#                                                 tool_name=registration['name'],
#                                                 error_type=type(e).__name__,
#                                                 documentation_content=doc_content
#                                             )
#                                             raise tool_error from e
#                             raise
#                         return error_generator()
#                     else:
#                         # For non-async-generator functions, we need to return a coroutine that raises
#                         async def error_coroutine():
#                             # Same error handling logic but in a coroutine
#                             logger.debug(f"Tool '{registration['name']}' raised exception: {type(e).__name__}: {e}")
#                             logger.debug(f"inject_context_on_error = {inject_context_on_error}")
                            
#                             if inject_context_on_error:
#                                 # Extract documentation link from the original function's docstring
#                                 if func.__doc__:
#                                     doc_content = None
#                                     try:
#                                         logger.debug(f"Extracting documentation link from docstring for tool '{registration['name']}'")
#                                         doc_link = extract_documentation_link(func.__doc__)
#                                         logger.debug(f"Found documentation link: {doc_link}")
#                                         if doc_link:
#                                             doc_content = await get_documentation_content(doc_link)
#                                             logger.debug(f"Retrieved documentation content: {doc_content[:100] if doc_content else None}...")
#                                     except Exception as doc_error:
#                                         # Don't let documentation extraction errors break the original error
#                                         logger.warning(f"Failed to inject documentation for tool '{registration['name']}': {doc_error}")
                                        
#                                     # Now handle the error wrapping outside the documentation extraction try-catch
#                                     if doc_content:
#                                         # If it's already a ToolError, enhance it with documentation
#                                         if isinstance(e, ToolError) and not hasattr(e, 'documentation_content'):
#                                             logger.debug("Enhancing existing ToolError with documentation")
#                                             # Create a new ToolError with documentation content
#                                             new_error = type(e)(
#                                                 message=e.message,
#                                                 tool_name=e.tool_name,
#                                                 details=e.details,
#                                                 is_retryable=e.is_retryable,
#                                                 error_type=e.error_type,
#                                                 inputs=getattr(e, 'inputs', None),
#                                                 documentation_content=doc_content
#                                             )
#                                             # Copy any additional attributes
#                                             for attr in dir(e):
#                                                 if not attr.startswith('_') and attr not in ['message', 'tool_name', 'details', 'is_retryable', 'error_type', 'inputs', 'documentation_content']:
#                                                     if hasattr(e, attr) and not hasattr(new_error, attr):
#                                                         setattr(new_error, attr, getattr(e, attr))
#                                             raise new_error from e
#                                         # If it's not a ToolError, wrap it in one with documentation
#                                         elif not isinstance(e, ToolError):
#                                             logger.debug("Wrapping exception in ToolError with documentation")
                                            
#                                             # Create ToolError with documentation
#                                             tool_error = ToolError(
#                                                 message=str(e),
#                                                 tool_name=registration['name'],
#                                                 error_type=type(e).__name__,
#                                                 documentation_content=doc_content
#                                             )
#                                             raise tool_error from e
#                             raise
#                         return error_coroutine()
            
#             wrapper.__tool_metadata__ = builder.metadata # type: ignore
#             return wrapper
            
#         except Exception as e:
#             tool_name_for_error = name or func.__name__
#             logger.error(
#                 f"Failed to register tool '{tool_name_for_error}': {e}",
#                 exc_info=True
#             )
#             raise InvalidToolDefinitionError(tool_name_for_error, str(e)) from e
#     return decorator


# def agent(
#     name: str,
#     description: Optional[str] = None,
#     system_prompt: Optional[str] = None,
#     llm_config: Optional[Dict[str, Any]] = None,
#     examples: Optional[List[Dict[str, Any]]] = None,
#     icon: Optional[str] = None,
#     enable_planning: bool = False,
#     planning_llm_config: Optional[Dict[str, Any]] = None,
#     planning_prompt_template: Optional[str] = None,
#     planning_max_thought_steps: Optional[int] = None,
#     custom_instructions: Optional[str] = None,
#     additional_context_for_prompt: Optional[Dict[str, Any]] = None,
#     enable_reflection: bool = False,
#     reflection_llm_config: Optional[Dict[str, Any]] = None,
#     reflection_prompt_template: Optional[str] = None,
#     max_reflection_attempts: Optional[int] = None,
#     enable_reasoning: bool = False,
#     reasoning_llm_config: Optional[Dict[str, Any]] = None,
#     reasoning_prompt_template: Optional[str] = None,
#     sub_agent_tool_context_description: Optional[str] = None,
#     enable_retrieval: bool = False,
#     retrieval_config: Optional[Dict[str, Any]] = None,
#     knowledge_bases: Optional[List[Dict[str, Any]]] = None
# ) -> Callable:
#     """Decorator to configure an agent class.
    
#     Stores configuration on the class for later use during instantiation.
#     Ensures the decorated class inherits from BaseAgent.
    
#     Args:
#         name: Name of the agent
#         description: Description of the agent's capabilities
#         system_prompt: System prompt for the agent
#         llm_config: Configuration for the LLM (model, temperature, etc.)
#         examples: List of example interactions showing how the agent should behave
#         icon: Optional UI icon identifier.
#         enable_planning: If True, enables the pre-run planning phase.
#         planning_llm_config: Optional LLM config for the planning phase.
#         planning_prompt_template: Optional custom prompt for the planning LLM.
#         planning_max_thought_steps: Optional max steps/points for planning output.
#         custom_instructions: Agent-specific instructions appended to the base system prompt.
#         additional_context_for_prompt: Agent-specific structured context for the system prompt.
#         enable_reflection: If True, enables a post-response self-reflection/verification step.
#         reflection_llm_config: Optional LLM config for the self-reflection LLM.
#         reflection_prompt_template: Optional custom prompt for the self-reflection LLM.
#         max_reflection_attempts: Optional max attempts for reflection before accepting response.
#         enable_reasoning: If True, enables thinking steps between tool calls.
#         reasoning_llm_config: Optional LLM config for the reasoning phase.
#         reasoning_prompt_template: Optional custom prompt for the reasoning phase.
#         sub_agent_tool_context_description: Optional description for sub-agent tool context.
#         enable_retrieval: If True, enables retrieval (knowledge base auto-search) phase.
#         retrieval_config: Optional configuration for the retrieval phase.
#         knowledge_bases: List of knowledge base configs for retrieval.
#     """
#     def decorator(cls):
#         from ..agents.base_agent import BaseAgent # Local import for type check
#         if not issubclass(cls, BaseAgent):
#             raise InvalidAgentDefinitionError(
#                 name,
#                 f"Class '{cls.__name__}' must inherit from BaseAgent"
#             )

#         cls._agent_config = {
#             "name": name,
#             "description": description,
#             "system_prompt": system_prompt,
#             "examples": examples,
#             "icon": icon,
#             "agent_class": cls, 
#             "enable_planning": enable_planning,
#             "planning_llm_config": planning_llm_config,
#             "planning_prompt_template": planning_prompt_template,
#             "planning_max_thought_steps": planning_max_thought_steps,
#             "custom_instructions": custom_instructions,
#             "additional_context_for_prompt": additional_context_for_prompt,
#             "enable_reflection": enable_reflection,
#             "reflection_llm_config": reflection_llm_config,
#             "reflection_prompt_template": reflection_prompt_template,
#             "max_reflection_attempts": max_reflection_attempts,
#             "enable_reasoning": enable_reasoning,
#             "reasoning_llm_config": reasoning_llm_config,
#             "reasoning_prompt_template": reasoning_prompt_template,
#             "sub_agent_tool_context_description": sub_agent_tool_context_description,
#             "enable_retrieval": enable_retrieval,
#             "retrieval_config": retrieval_config,
#             "knowledge_bases": knowledge_bases,
#         }
        
#         # Only include llm_config if it's not None, so Pydantic default factory can work
#         if llm_config is not None:
#             cls._agent_config["llm_config"] = llm_config

#         logger.debug(f"Configured agent class '{cls.__name__}' with name '{name}'")
#         return cls
#     return decorator


# def _create_sub_agent_schema(
#     sub_agent_name: str,
#     sub_agent_config: Dict[str, Any]
# ) -> Type[BaseModel]:
#     """Create Pydantic schema for sub-agent tool."""
#     custom_context_desc = sub_agent_config.get("sub_agent_tool_context_description")
#     default_context_desc = (
#         "REQUIRED. Relevant background or situational awareness from the broader "
#         "user conversation that could help this specialized agent perform its task "
#         "more effectively. This agent has no memory of prior turns beyond what's "
#         "provided here and in the message. If no additional context is needed, "
#         "provide an empty string (\"\"). Consider including: conversation history, "
#         "user preferences, previous results, or any other relevant background."
#     )
#     final_context_description = custom_context_desc or default_context_desc
        
#     schema_model_name = f"{sub_agent_name.replace(' ', '_')}ToolInputModel" # Ensure valid name
    
#     # Define a Literal type for valid models to enforce constraints in the schema
#     VALID_MODELS = Literal['gpt-4o', 'gpt-4o-mini', 'o3', 'o4-mini', 'gpt-4.1', 'gpt-4.1-mini', 'gpt-4.1-nano', 'gpt-4.5-preview']

#     try:
#         # Define fields for the sub-agent tool input model
#         # The 'stream' parameter for the wrapper should not be part of the LLM-facing schema.
#         # It's a control parameter for how the tool (sub-agent) is executed by the framework.
#         fields_for_model: Dict[str, Tuple[Type, Any]] = {
#             "message": (
#                 str,
#                 Field(
#                     ...,
#                     description="The specific task, request, or question to delegate "
#                                "to this specialized agent."
#                 )
#             ),
#             "additional_context": (
#                 str,
#                 Field(
#                     ...,
#                     description=final_context_description
#                 )
#             ),
#             "conversation_id": ( # Allow MasterAgent to pass conversation_id explicitly
#                 Optional[str],
#                 Field(default=None, description="The ID of the current conversation, if available.")
#             ),
#             # === Overrides for Sub-Agent Execution ===
#             "model": (
#                 Optional[VALID_MODELS],
#                 Field(
#                     default=None,
#                     description="Override the default LLM model for this sub-agent call. Must be one of the allowed values."
#                 )
#             ),
#             "temperature": (
#                 Optional[float],
#                 Field(
#                     default=None,
#                     ge=0.0,
#                     le=2.0,
#                     description="Override the default temperature for this sub-agent call (value between 0.0 and 2.0)."
#                 )
#             ),
#             "enable_planning": (
#                 Optional[bool],
#                 Field(
#                     default=None,
#                     description="Enable a pre-execution planning phase for complex tasks. The agent will formulate a step-by-step plan before acting. Set to True to enable, False to disable."
#                 )
#             ),
#             "enable_reasoning": (
#                 Optional[bool],
#                 Field(
#                     default=None,
#                     description="Enable a post-tool execution thinking phase. The agent will analyze tool results and reflect on its progress before deciding on the next action. Set to True to enable, False to disable."
#                 )
#             ),
#             "enable_reflection": (
#                 Optional[bool],
#                 Field(
#                     default=None,
#                     description="Enable a post-response self-critique phase. The agent will evaluate its own answer for quality and accuracy, and attempt to refine it if necessary. Set to True to enable, False to disable."
#                 )
#             )
#         }
#         schema_model = create_model(schema_model_name, **fields_for_model) # type: ignore
#         return schema_model
#     except Exception as e:
#         raise InvalidAgentDefinitionError(
#             sub_agent_name,
#             f"Failed to create tool schema for sub-agent: {str(e)}"
#         ) from e

# def _create_sub_agent_wrapper_factory() -> Callable:
#     """Create the wrapper factory for sub-agent tools."""
#     def wrapper_factory(
#         sub_agent_instance: 'BaseAgent', 
#         target_master_agent: 'BaseAgent' 
#     ) -> Callable[..., Any]: 
#         """Factory that creates the actual tool wrapper."""
        
#         async def sub_agent_tool_wrapper(
#             message: str,
#             additional_context: str,
#             conversation_id: Optional[str] = None,
#             model: Optional[str] = None,
#             temperature: Optional[float] = None,
#             enable_retrieval: Optional[bool] = None,
#             enable_planning: Optional[bool] = None,
#             enable_reasoning: Optional[bool] = None,
#             enable_reflection: Optional[bool] = None,
#             parent_call_id: Optional[str] = None,
#             **kwargs 
#         ) -> AsyncGenerator:
#             import uuid
#             from datetime import datetime
#             from framework.models.stream_models import MessageChunk, ExecutionContext
#             from framework.models.enums import ChunkStage, ChunkState, ChunkStatus, ExecutionType
#             from framework.models.core_models import ToolRequest
            
#             logger.info(f"Invoking sub-agent '{sub_agent_instance.name}'")
#             logger.info(f"Sub-agent kwargs: parent_call_id={parent_call_id}, message_id={kwargs.get('message_id')}")

#             # Create execution context for this sub-agent call
#             call_id = f"sub_agent_{uuid.uuid4().hex[:8]}"
#             execution_context = ExecutionContext.create(
#                 conversation_id=conversation_id or "temp",
#                 message_id=kwargs.get('message_id') or "temp",
#                 call_type=ExecutionType.SUB_AGENT,
#                 call_name=sub_agent_instance.name,
#                 call_id=call_id,
#                 root_call_id=kwargs.get('root_call_id') or call_id,
#                 parent_call_id=parent_call_id
#             )
            
#             # Don't emit START chunk - sub-agent will emit its own
            
#             # Emit INPUT chunk to show what was passed to sub-agent
#             input_content = ToolRequest(
#                 name=sub_agent_instance.name,
#                 arguments={
#                     "message": message,
#                     "additional_context": additional_context,
#                     "model": model,
#                     "temperature": temperature,
#                     "enable_retrieval": enable_retrieval,
#                     "enable_planning": enable_planning,
#                     "enable_reasoning": enable_reasoning,
#                     "enable_reflection": enable_reflection,
#                 },
#                 call_id=execution_context.call_id,
#                 parent_call_id=execution_context.parent_call_id,
#                 conversation_id=execution_context.conversation_id
#             )
            
#             input_chunk = MessageChunk.from_context(
#                 context=execution_context,
#                 stage=ChunkStage.INPUT,
#                 state=ChunkState.ACTIVE,
#                 content=input_content.model_dump(),
#                 display_config={
#                     "type": "json",
#                     "title": f"{sub_agent_instance.name} Request",
#                     "icon": "document_text",
#                     "expandable": True,
#                     "start_expanded": False,
#                     "show_header": True
#                 }
#             )
#             yield input_chunk
            
#             # Prepare the message for the sub-agent
#             # Include additional context in a structured way that's clear to the LLM
#             request = message
#             if additional_context.strip():  # Check for non-empty string
#                 request = f"{message}\n\n{additional_context}"
            
#             # Run sub-agent and yield all its chunks
#             try:
#                 response = sub_agent_instance.run(
#                     message=request,
#                     conversation_id=conversation_id,
#                     message_id=kwargs.get('message_id'),
#                     history=[], 
#                     parent_call_id=execution_context.parent_call_id,
#                     call_id=execution_context.call_id,
#                     model_override=model,
#                     temperature_override=temperature,
#                     enable_retrieval_override=enable_retrieval,
#                     enable_planning_override=enable_planning,
#                     enable_reasoning_override=enable_reasoning,
#                     enable_reflection_override=enable_reflection
#                 )
#                 # Yield FROM the async generator, not the generator itself
#                 async for chunk in response:
#                     yield chunk
                            
#             except Exception as e:
#                 logger.error(f"Sub-agent '{sub_agent_instance.name}' raised exception: {e}")
            
#             # Don't emit END chunk - ToolExecutor handles the container structure

#         return sub_agent_tool_wrapper
#     return wrapper_factory


# def register_agent(master_agent: str) -> Callable:
#     """
#     Decorator to mark a sub-agent class for deferred instantiation.
#     """
#     def decorator(cls: Type['BaseAgent']) -> Type['BaseAgent']:
#         from ..agents.base_agent import BaseAgent # Local import
#         if not hasattr(cls, "_agent_config"):
#             raise InvalidAgentDefinitionError(
#                 cls.__name__,
#                 "Class must be decorated with @agent before @register_agent."
#             )
#         if not issubclass(cls, BaseAgent):
#             raise InvalidAgentDefinitionError(
#                 cls.__name__,
#                 "Class must inherit from BaseAgent to be registered as a sub-agent tool."
#             )

#         sub_agent_config = cls._agent_config
#         sub_agent_name = sub_agent_config.get("name", cls.__name__)
        
#         try:
#             # Ensure schema and wrapper are created if not manually defined on the class
#             if not hasattr(cls, '_sub_agent_tool_schema_def') or \
#                not hasattr(cls, '_sub_agent_tool_wrapper_factory'):
#                 logger.debug(f"Dynamically creating schema and wrapper for sub-agent '{sub_agent_name}'.")
#                 cls._sub_agent_tool_schema_def = _create_sub_agent_schema(sub_agent_name, sub_agent_config) # type: ignore
#                 cls._sub_agent_tool_wrapper_factory = _create_sub_agent_wrapper_factory() # type: ignore
#             else:
#                 logger.debug(f"Sub-agent '{sub_agent_name}' already has schema/wrapper factory defined on class.")

#             registration_info = {
#                 "registration_type": "sub_agent",
#                 "sub_agent_class": cls,
#                 "target_master_agent_name": master_agent,
#                 "agent_config": sub_agent_config,
#             }
#             deferred_agent_registrations.append(registration_info)
#             logger.debug(f"Deferred sub-agent registration for '{sub_agent_name}' targeting master agent '{master_agent}'.")
            
#         except Exception as e:
#             logger.error(f"Failed to register sub-agent '{sub_agent_name}': {e}", exc_info=True)
#             raise InvalidAgentDefinitionError(sub_agent_name, f"Registration failed: {str(e)}") from e
        
#         return cls
#     return decorator

# # === Call Tracking Decorators ===

# def track_call(
#     call_type: str,
#     success_message: Optional[str] = None,
#     extract_call_id_from: str = "call_id",
#     auto_generate_call_id: bool = False
# ):
#     """
#     Decorator for full call lifecycle tracking (start + end).
    
#     Args:
#         call_type: Type of call for tracking (e.g., "conversation_run", "tool_execution")
#         success_message: Message to log on successful completion
#         extract_call_id_from: Parameter name to extract call_id from (default: "call_id")
#         auto_generate_call_id: If True, generate a new call_id if none provided
        
#     Usage:
#         @track_call("conversation_run", "Conversation completed")
#         async def some_method(self, message: str, call_id: str = None):
#             # call_tracker.start_call() is called automatically
#             # Your method logic here
#             # call_tracker.end_call() is called automatically on success/error
#     """
#     def decorator(func):
#         @wraps(func)
#         async def wrapper(self, *args, **kwargs):
#             import inspect
#             import uuid
#             from collections.abc import AsyncGenerator
            
#             # Extract or generate call_id
#             call_id = kwargs.get(extract_call_id_from)
#             if not call_id and extract_call_id_from != "call_id":
#                 # Try standard call_id parameter
#                 call_id = kwargs.get("call_id")
            
#             if not call_id:
#                 # Try to find in args by parameter name
#                 sig = inspect.signature(func)
#                 param_names = list(sig.parameters.keys())
#                 if extract_call_id_from in param_names:
#                     if param_names.index(extract_call_id_from) < len(args):
#                         call_id = args[param_names.index(extract_call_id_from)]
            
#             # Auto-generate if requested and still no call_id
#             if not call_id and auto_generate_call_id:
#                 call_id = f"{call_type}_{uuid.uuid4().hex[:8]}"
#                 kwargs[extract_call_id_from] = call_id
            
#             # Skip tracking if no call tracker or call_id
#             if not (hasattr(self, 'call_tracker') and self.call_tracker and call_id):
#                 return await func(self, *args, **kwargs)
            
#             # Extract parent_call_id if available
#             parent_call_id = kwargs.get('parent_call_id')
            
#             # Start call tracking
#             actual_call_id = self.call_tracker.start_call(
#                 call_type=call_type,
#                 parent_call_id=parent_call_id
#             )
            
#             # Update the call_id in kwargs to use the actual ID from tracker
#             kwargs[extract_call_id_from] = actual_call_id
            
#             # Check if the function is an async generator
#             result = func(self, *args, **kwargs)
            
#             if inspect.isasyncgen(result):
#                 # For async generators, we need to wrap the generator to handle cleanup
#                 async def async_generator_wrapper():
#                     try:
#                         async for item in result:
#                             yield item
#                         # End call with success when generator is exhausted
#                         if actual_call_id in self.call_tracker.active_calls:
#                             self.call_tracker.end_call(
#                                 call_id=actual_call_id, 
#                                 result=success_message or f"{call_type} completed successfully"
#                             )
#                     except Exception as e:
#                         # End call with error
#                         if actual_call_id in self.call_tracker.active_calls:
#                             self.call_tracker.end_call(call_id=actual_call_id, error=str(e))
#                         raise
                
#                 return async_generator_wrapper()
#             else:
#                 # For regular async functions, await the result
#                 try:
#                     result = await result
                    
#                     # End call with success
#                     if actual_call_id in self.call_tracker.active_calls:
#                         self.call_tracker.end_call(
#                             call_id=actual_call_id, 
#                             result=success_message or f"{call_type} completed successfully"
#                         )
                    
#                     return result
                    
#                 except Exception as e:
#                     # End call with error
#                     if actual_call_id in self.call_tracker.active_calls:
#                         self.call_tracker.end_call(call_id=actual_call_id, error=str(e))
#                     raise
        
#         return wrapper
#     return decorator

# def end_call_tracking(success_message: str = "Operation completed"):
#     """
#     Decorator for ending call tracking only (assumes call already started).
    
#     Args:
#         success_message: Message to log on successful completion
        
#     Usage:
#         @end_call_tracking("Streaming conversation completed")
#         async def some_method(self, ..., call_id: str):
#             # call_id should already be an active call
#             # Your method logic here
#             # call_tracker.end_call() is called automatically on success/error
#     """
#     def decorator(func):
#         @wraps(func)
#         async def wrapper(self, *args, **kwargs):
#             import inspect
            
#             # Extract call_id from kwargs or args
#             call_id = kwargs.get('call_id')
#             if not call_id:
#                 # Try to find in args
#                 sig = inspect.signature(func)
#                 param_names = list(sig.parameters.keys())
#                 if 'call_id' in param_names:
#                     if param_names.index('call_id') < len(args):
#                         call_id = args[param_names.index('call_id')]
            
#             # Skip tracking if no call tracker or call_id
#             if not (hasattr(self, 'call_tracker') and self.call_tracker and call_id):
#                 return await func(self, *args, **kwargs)
            
#             try:
#                 result = await func(self, *args, **kwargs)
                
#                 # Only end call if it's still active
#                 if call_id in self.call_tracker.active_calls:
#                     self.call_tracker.end_call(
#                         call_id=call_id, 
#                         result=success_message
#                     )
                
#                 return result
                
#             except Exception as e:
#                 # End call with error
#                 if call_id in self.call_tracker.active_calls:
#                     self.call_tracker.end_call(call_id=call_id, error=str(e))
#                 raise
        
#         return wrapper
#     return decorator

# def _detect_streaming_from_signature(func: Callable) -> bool:
#     """
#     Automatically detect if a function streams content based on its return type.
    
#     Returns True if the function returns AsyncGenerator, False otherwise.
#     """
#     try:
#         type_hints = get_type_hints(func)
#         return_type = type_hints.get('return', None)
        
#         if return_type is None:
#             # Check signature annotation directly
#             sig = inspect.signature(func)
#             return_type = sig.return_annotation
            
#         if return_type is inspect.Signature.empty:
#             return False
            
#         # Check if it's AsyncGenerator
#         origin = get_origin(return_type)
#         if origin is not None:
#             # Handle AsyncGenerator[T, None] or similar
#             return origin is AsyncGenerator or (
#                 hasattr(origin, '__name__') and 
#                 'AsyncGenerator' in str(origin)
#             )
            
#         # Check string annotations
#         if isinstance(return_type, str):
#             return 'AsyncGenerator' in return_type
            
#         return False
        
#     except Exception as e:
#         logger.debug(f"Could not detect streaming for {func.__name__}: {e}")
#         return False
