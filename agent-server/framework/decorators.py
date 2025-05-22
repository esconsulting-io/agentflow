"""
This module provides decorators used to configure and register components
within the agent framework, facilitating a declarative approach to defining
agent behaviors, tools, and their interactions.

Decorators included:
- @tool: Registers a Python function as a callable tool for an agent.
  It extracts metadata (name, description, argument schema) from the function
  and its docstring/type hints. It supports deferred registration, meaning
  tool definitions are collected and then processed during a bootstrap phase
  to create and register BaseTool instances with the appropriate agent's
  ToolManager. It also handles retry configurations for the tool.

- @agent: Configures a class that inherits from BaseAgent. It allows setting
  core agent properties like name, description, system_prompt, default LLM
  configuration, UI icon, examples, and reasoning/self-reflection settings.
  This configuration is stored on the class and used by BaseAgent.__init__
  during instantiation, with a defined precedence for how arguments from
  instantiation, decorator, and BaseAgent defaults are applied.

- @register_agent: Marks a sub-agent class (which must also be decorated
  with @agent) for deferred instantiation and registration as a callable
  tool onto a specified master agent. This enables a hierarchical agent
  structure where specialized sub-agents can be invoked by a primary agent.

These decorators help in organizing the codebase by keeping agent and tool
definitions close to their implementing classes/functions while centralizing
the registration and instantiation logic, typically handled in a bootstrap
process.
"""

import ast
import asyncio
import inspect
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from functools import wraps
from typing import TYPE_CHECKING, Any, Union, get_type_hints, Optional, Dict, List

from pydantic import BaseModel, Field, ValidationError, create_model, field_validator

# Use TYPE_CHECKING to avoid circular import issues with type hints
if TYPE_CHECKING:
    from .base_agent import BaseAgent

from .registry import deferred_registrations

from .models import RetryStrategy, RetryConfig, ToolExample

# Import specific constants directly from config.py
from core.config import DEFAULT_AGENT_LLM_CONFIG

logger = logging.getLogger(__name__)

@dataclass
class ToolMetadata:
    agent: list[str]  # List of agent names this tool is registered with
    name: str
    description: str
    args_schema: type[BaseModel] | None = None
    tags: list[str] | None = None
    group: str | None = None
    icon: str | None = None
    callable_type: str = "tool"
    
    # Retry configuration
    max_retries: int | None = 3
    retry_strategy: RetryStrategy | None = None
    retry_delay: float | None = None
    backoff_factor: float | None = None
    retry_on_exceptions: list[type[Exception]] | None = None
    max_retry_time: float | None = None
    
    # Examples and parameter descriptions
    examples: list[ToolExample] | None = None
    param_descriptions: dict[str, str] | None = None


def extract_examples_from_docstring(docstring: str) -> list[ToolExample]:
    """
    Extract examples from a docstring and attempt to parse into ToolExample objects.
    Looks for sections marked with "Examples:" and parses doctest-like format.
    """
    if not docstring:
        return []
    
    parsed_examples: list[ToolExample] = []
    # Find the Examples section
    match = re.search(
        r"Examples?:(.*?)(?:$|(?:\\n\\s*\\n)|\\Z)", docstring, re.DOTALL | re.IGNORECASE
    )
    if not match:
        return []
    
    examples_text = match.group(1).strip()
    doctest_examples = re.findall(
        r">>>(.+?)(?:\\n(?!>>>)(.+?))?(?=\\n>>>|\\Z)", examples_text, re.DOTALL
    )
    
    for input_code, output_code in doctest_examples:
        input_dict = None
        output_val = None
        example_desc = None  # Potential future enhancement: parse descriptions too

        try:
            input_code = input_code.strip()
            # Focus on parsing key=value pairs for the input dictionary
            func_match = re.match(
                r"[a-zA-Z0-9_]+\((.*)\)", input_code
            )  # Match func(...)
            if func_match:
                params_str = func_match.group(1).strip()
                params = {}
                # Simplified key=value parsing (adjust regex if needed)
                kwarg_matches = re.findall(
                    r"(\w+)\s*=\s*(\'.*?\'|\".*?\"|\[.*?\]|\{.*?\}|[^,]+)", params_str
                )
                for key, value_str in kwarg_matches:
                    key = key.strip()
                    value_str = value_str.strip()
                    try:
                        params[key] = ast.literal_eval(value_str)
                    except (ValueError, SyntaxError) as parse_error:
                        logger.warning(
                            f"Could not parse example param value '{value_str}' for key '{key}' in '{input_code}': {parse_error}"
                        )
                        continue
                input_dict = params
            else:
                # Maybe it's just a dictionary literal?
                try:
                    parsed_literal = ast.literal_eval(input_code)
                    if isinstance(parsed_literal, dict):
                        input_dict = parsed_literal
                    else:
                        logger.warning(
                            f"Docstring example input '{input_code}' is not a function call or dictionary literal."
                        )
                        continue  # Skip example
                except (ValueError, SyntaxError):
                    logger.warning(
                        f"Could not parse docstring example input: '{input_code}'"
                    )
                    continue  # Skip example

            # Parse output
            if output_code:
                output_code = output_code.strip()
                try:
                    output_val = ast.literal_eval(output_code)
                except (ValueError, SyntaxError) as parse_error:
                    logger.warning(
                        f"Could not parse example output value '{output_code}': {parse_error}"
                    )
                    output_val = f"Error: Could not parse output ({parse_error})"

            # Create ToolExample if input was successfully parsed as a dict
            if input_dict is not None:
                try:
                    parsed_examples.append(
                        ToolExample(
                            input=input_dict,
                            output=output_val,
                            description=example_desc,
                        )
                    )
                except ValidationError as e:
                    logger.warning(
                        f"Failed validation creating ToolExample from docstring ({input_dict=}, {output_val=}): {e}"
                    )

        except Exception as e:
            logger.warning(
                f"Failed to process example block: Input='{input_code}', Output='{output_code}'. Error: {e}",
                exc_info=False,
            )
            continue
    
    return parsed_examples


def extract_param_descriptions(docstring: str) -> dict[str, str]:
    """
    Extract parameter descriptions from a docstring.
    
    Supports several docstring formats including Google style, NumPy style, and reST.
    """
    if not docstring:
        return {}
    
    param_descriptions = {}
    
    # Check for Google style docstrings
    args_match = re.search(
        r"Args:(.*?)(?:$|(?:\n\s*\n)|\Z|Returns:|\n\s*Yields:|\n\s*Raises:)",
        docstring,
        re.DOTALL,
    )
    if args_match:
        args_text = args_match.group(1)
        # Regex to find 'param_name:' or 'param_name (type):' followed by description
        param_matches = re.findall(
            r"^\s*(\w+)(?:\s*\(.+?\))?:\s*(.*?)(?=\n\s*\w+(?:\s*\(.+?\))?:|\Z)",
            args_text,
            re.DOTALL | re.MULTILINE,
        )
        for param_name, description in param_matches:
            param_descriptions[param_name] = " ".join(
                description.strip().split()
            )  # Clean whitespace
        if param_descriptions:
            return param_descriptions  # Return if found to avoid mixing styles
    
    # Check for reST style docstrings
    rest_matches = re.findall(
        r":param\s+(\w+):(.*?)(?=$|(?:\n\s*:param)|\n\s*:type|\n\s*:return|\n\s*:raises|\n\s*:rtype)",
        docstring,
        re.DOTALL,
    )
    if rest_matches:
        for param_name, description in rest_matches:
            param_descriptions[param_name] = " ".join(
                description.strip().split()
            )  # Clean whitespace
        if param_descriptions:
            return param_descriptions
    
    # Check for NumPy style docstrings
    np_match = re.search(
        r"Parameters\n-+\n(.*?)(?:\n\n|\Z|Returns\n-+|Other Parameters\n-+|Raises\n-+|See Also\n-+|Notes\n-+|Examples\n-+)",
        docstring,
        re.DOTALL,
    )
    if np_match:
        params_text = np_match.group(1).strip()
        # Split based on lines starting with a word character (potential param name)
        # Lookbehind assertion ensures we split correctly even if description spans multiple lines
        param_blocks = re.split(r"\n(?=\w)", params_text)
        for block in param_blocks:
            block = block.strip()
            if not block:
                continue
            # Match 'param_name : type' or 'param_name'
            param_header_match = re.match(r"(\w+)(?:\s*:\s*.*)?", block)
            if param_header_match:
                param_name = param_header_match.group(1)
                # The rest of the block is the description
                description = (
                    block[len(param_name) :].split(":", 1)[-1].strip()
                )  # Get text after name and optional type
                param_descriptions[param_name] = " ".join(
                    description.split()
                )  # Clean whitespace
    
    return param_descriptions


def _generate_pydantic_model_from_signature(
    func: Callable[..., Any], func_name: str, param_descriptions: dict[str, str]
) -> type[BaseModel]:
    """Dynamically creates a Pydantic model from a function signature."""
    sig = inspect.signature(func)
    fields = {}
    try:
        # Attempt to resolve forward references if any
        type_hints = get_type_hints(func)
    except Exception as e:
        logger.warning(
            f"Could not resolve type hints for {func_name}: {e}. Falling back to signature."
        )
        # Fallback: Use annotations directly, might contain strings (forward refs)
        type_hints = {p.name: p.annotation for p in sig.parameters.values()}

    for name, param in sig.parameters.items():
        # Skip self/cls if it's a method (though tools are typically functions)
        if name in ("self", "cls"):
            continue

        # Get type hint, default to Any if missing or unresolvable
        param_type = type_hints.get(name, Any)
        if (
            param_type is inspect.Parameter.empty
            or param_type is inspect.Signature.empty
        ):
            param_type = Any
            logger.warning(
                f"Missing type hint for parameter '{name}' in tool '{func_name}'. Defaulting to Any."
            )

        # Handle cases where get_type_hints fails but annotation exists (e.g., forward refs not resolved)
        # Pydantic V2 often handles string annotations directly during model creation.
        if isinstance(param_type, str):
            logger.debug(
                f"Parameter '{name}' in tool '{func_name}' has string annotation '{param_type}'. Pydantic will attempt resolution."
            )
            # Keep the string type, let Pydantic handle it

        # Get default value
        default_value = param.default

        # Get description from parsed docstring
        description = param_descriptions.get(name)

        # Create Pydantic Field
        if default_value is inspect.Parameter.empty:
            # Required parameter
            fields[name] = (param_type, Field(..., description=description))
        else:
            # Optional parameter with default value
            fields[name] = (
                param_type,
                Field(default=default_value, description=description),
            )

    # Create the dynamic model
    # Ensure the model name is a valid identifier
    safe_model_name = re.sub(r"\W|^(?=\d)", "_", f"{func_name.capitalize()}InputModel")
    if not safe_model_name[0].isalpha() and safe_model_name[0] != "_":
        safe_model_name = (
            "_" + safe_model_name
        )  # Ensure starts with letter or underscore

    dynamic_model = create_model(safe_model_name, **fields)
    logger.debug(
        f"Dynamically generated Pydantic model '{safe_model_name}' for tool '{func_name}'"
    )
    return dynamic_model


def tool(
    # type hint: agent should primarily be a string name now
    agent: str | None = None, # Default target agent name (e.g., "MasterAgent") or None
    name: str | None = None,
    description: str | None = None,
    args_schema: type[BaseModel] | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    callable_type: str = "tool",
    retry_config: RetryConfig | None = None,
    examples: list[ToolExample] | None = None,
    inject_context_on_error: bool = False,
) -> Callable:
    """
    Decorator factory to register a function as a callable tool for agents
    using DEFERRED registration via bootstrap.py.
    """
    if retry_config is None:
        retry_config = RetryConfig()

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:

        nonlocal args_schema

        if not asyncio.iscoroutinefunction(func):
            logger.warning(
                f"Tool function '{func.__name__}' is not async. Consider making it async."
            )

        tool_name = name or func.__name__
        docstring = inspect.getdoc(func) or ""
        tool_description = (
            description
            or docstring.split("\n\n", 1)[0].strip()
            or f"Tool '{tool_name}'"
        )

        # Example and param description extraction
        tool_examples = examples or []
        if not tool_examples and docstring:
            extracted_examples = extract_examples_from_docstring(docstring)
            if extracted_examples:
                tool_examples = extracted_examples
        param_descriptions = extract_param_descriptions(docstring)

        # Dynamic Schema Generation
        if args_schema is None:
            try:
                args_schema = _generate_pydantic_model_from_signature(
                    func, tool_name, param_descriptions
                )
            except Exception as e:
                logger.error(
                    f"Failed to automatically generate Pydantic model for tool '{tool_name}': {e}",
                    exc_info=True,
                )
                args_schema = None

        # --- Store metadata on the function (optional but can be useful) ---
        # agent_name_str = agent or "MasterAgent" # Determine target name string
        # func.__tool_metadata__ = ToolMetadata(
        #     agent=[agent_name_str], # Store target name
        #     name=tool_name,
        #     description=tool_description,
        #     # ... rest of metadata ...
        # )

        # --- Prepare registration dictionary for DEFERRED processing ---
        # This dictionary contains everything needed to create BaseTool later
        registration_dict = {
            "registration_type": "standard_tool",
            "func": func,
            "name": tool_name,
            "description": tool_description,
            "args_schema": args_schema,
            "tags": tags,
            "group": group,
            "icon": icon,
            "callable_type": callable_type,
            "max_retries": (
                retry_config.max_retries
                if retry_config.strategy != RetryStrategy.NONE
                else None
            ),
            "retry_strategy": retry_config.strategy,
            "retry_delay": retry_config.delay,
            "backoff_factor": retry_config.backoff_factor,
            "retry_on_exceptions": retry_config.retry_on_exceptions,
            "max_retry_time": retry_config.max_retry_time,
            "examples": tool_examples,
            "param_descriptions": param_descriptions,
            "inject_context_on_error": inject_context_on_error,
            "target_agent_name": agent or "MasterAgent" # Default to MasterAgent if None
        }

        # --- Add to deferred list ---
        target_agent_name_log = registration_dict["target_agent_name"]
        logger.debug(
            f"Processing deferred registration for tool '{tool_name}' targeting agent name '{target_agent_name_log}'"
        )
        deferred_registrations.append(registration_dict)
        logger.debug(
            f"Added '{tool_name}' to deferred list for '{target_agent_name_log}'"
        )


        # Keep the wrapper, it doesn't harm anything
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # This wrapper is less critical now but harmless
            logger.debug(f"Executing tool '{tool_name}' via wrapper (raw call).")
            if asyncio.iscoroutinefunction(func):
                return await func(*args, **kwargs)
            else:
                return func(*args, **kwargs)

        return wrapper

    return decorator


def agent(
    name: str,
    description: Optional[str] = None,
    system_prompt: Optional[str] = None,
    llm_config: Optional[Dict[str, Any]] = None,
    examples: Optional[List[Dict[str, Any]]] = None,
    icon: Optional[str] = None,
    enable_reasoning: bool = False,
    reasoning_llm_config: Optional[Dict[str, Any]] = None,
    reasoning_prompt_template: Optional[str] = None,
    reasoning_max_thought_steps: Optional[int] = None,
    custom_instructions: Optional[str] = None,
    additional_context_for_prompt: Optional[Dict[str, Any]] = None,
    enable_self_reflection: bool = False,
    reflection_llm_config: Optional[Dict[str, Any]] = None,
    reflection_prompt_template: Optional[str] = None,
) -> Callable:
    """Decorator to configure an agent class.
    
    Stores configuration on the class for later use during instantiation.
    Ensures the decorated class inherits from BaseAgent.
    
    Args:
        name: Name of the agent
        description: Description of the agent's capabilities
        system_prompt: System prompt for the agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        examples: List of example interactions showing how the agent should behave
        icon: Optional UI icon identifier.
        enable_reasoning: If True, enables the pre-run reasoning phase.
        reasoning_llm_config: Optional LLM config for the reasoning phase.
        reasoning_prompt_template: Optional custom prompt for the reasoning LLM.
        reasoning_max_thought_steps: Optional max steps/points for reasoning output.
        custom_instructions: Agent-specific instructions appended to the base system prompt.
        additional_context_for_prompt: Agent-specific structured context for the system prompt.
        enable_self_reflection: If True, enables a post-response self-reflection/verification step.
        reflection_llm_config: Optional LLM config for the self-reflection LLM.
        reflection_prompt_template: Optional custom prompt for the self-reflection LLM.
    """
    
    def decorator(cls):
        from .base_agent import BaseAgent # Local import for type check
        if not issubclass(cls, BaseAgent):
            raise TypeError(f"Class '{cls.__name__}' must inherit from BaseAgent to use @agent.")

        # Note: llm_config here is Optional[Dict]. If None is passed from decorator, 
        # BaseAgent.__init__ will use its own logic to pick DEFAULT_AGENT_LLM_CONFIG.
        # This aligns with how BaseAgent.__init__ handles precedence.
        
        cls._agent_config = {
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            "llm_config": llm_config, # Pass as is; BaseAgent.__init__ handles None
            "examples": examples,
            "icon": icon,
            "agent_class": cls, # Store the class itself for deferred instantiation
            "enable_reasoning": enable_reasoning,
            "reasoning_llm_config": reasoning_llm_config,
            "reasoning_prompt_template": reasoning_prompt_template,
            "reasoning_max_thought_steps": reasoning_max_thought_steps,
            "custom_instructions": custom_instructions,
            "additional_context_for_prompt": additional_context_for_prompt,
            "enable_self_reflection": enable_self_reflection,
            "reflection_llm_config": reflection_llm_config,
            "reflection_prompt_template": reflection_prompt_template,
        }
        logger.debug(f"Configured agent class '{cls.__name__}' with config: {cls._agent_config}")
        return cls
    return decorator


def register_agent(master_agent: str) -> Callable:
    """
    Decorator factory to mark a sub-agent class for deferred instantiation
    and subsequent registration as a tool onto the specified master agent (by name).
    
    Args:
        master_agent: The NAME of the master agent instance to which this
                      sub-agent (as a tool) will be registered.
    """
    def decorator(cls):
        from .base_agent import BaseAgent # Local import
        if not hasattr(cls, "_agent_config"):
            raise TypeError(
                f"Class '{cls.__name__}' must be decorated with @agent before @register_agent."
            )
        if not issubclass(cls, BaseAgent):
            raise TypeError(
                f"Class '{cls.__name__}' must inherit from BaseAgent to be registered."
            )

        sub_agent_config = cls._agent_config
        if "agent_class" not in sub_agent_config:
             logger.error(f"Internal Error: agent_class missing in config for {cls.__name__}. Sub-agent cannot be registered.")
             return cls 

        deferred_entry = {
            "registration_type": "sub_agent",
            "sub_agent_class": sub_agent_config["agent_class"],
            "target_master_agent_name": master_agent,
            "agent_config": sub_agent_config,
        }
        deferred_registrations.append(deferred_entry)
        logger.debug(f"Deferred sub-agent registration for '{sub_agent_config.get('name')}' targeting master agent name '{master_agent}'.")
        return cls
    return decorator
