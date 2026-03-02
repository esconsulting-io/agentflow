"""
Tool Decorator

A decorator for creating tools with modern type safety, robust docstring parsing,
and proper method binding support.

Usage:
    @tool
    def add_numbers(x: int, y: int) -> int:
        '''Add two numbers together.

        Args:
            x: First number to add
            y: Second number to add

        Returns:
            Sum of the two numbers
        '''
        return x + y

    @tool(name="calculator", description="Math operations")
    def multiply(a: float, b: float) -> float:
        '''Multiply two numbers.

        Args:
            a: First number
            b: Second number
        '''
        return a * b
"""

import ast
import inspect
import re
from collections.abc import Callable
from typing import (
    Any,
    Optional,
    TypeVar,
    Union,
    get_type_hints,
    overload,
)

try:
    from typing import ParamSpec
except ImportError:
    from typing_extensions import ParamSpec

import docstring_parser
from pydantic import BaseModel

from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.registry import global_tool_registry
from framework.tools.tool import Tool

logger = get_logger()

# Modern typing for better type safety
P = ParamSpec("P")  # Captures function parameters
R = TypeVar("R")  # Captures return type


# === Simple Data Models ===
class ToolExample(BaseModel):
    """Example usage for a tool."""

    input: dict[str, Any]
    output: Any
    description: str | None = None


# === Enhanced Helper Functions ===


def _normalize_target_agents(agent: str | list[str] | None) -> list[str] | None:
    """Normalize decorator agent targeting to a stable list."""
    if agent is None:
        return None
    if isinstance(agent, str):
        normalized = [agent.strip()] if agent.strip() else []
    elif isinstance(agent, list):
        normalized = [
            value.strip()
            for value in agent
            if isinstance(value, str) and value.strip()
        ]
    else:
        raise TypeError(f"agent must be str | list[str] | None, got {type(agent)}")

    # Preserve first-seen order while removing duplicates.
    if not normalized:
        return None
    return list(dict.fromkeys(normalized))


def _map_return_annotation_to_openai_type(annotation: Any) -> str | None:
    """
    Map a Python return annotation to an OpenAI-friendly JSON Schema base type string.
    Returns None if the annotation is missing or cannot be determined.
    """
    try:
        if annotation in (inspect.Signature.empty, None):
            return None

        type_map = {
            str: "string",
            int: "integer",
            float: "number",
            bool: "boolean",
            list: "array",
            dict: "object",
        }

        if annotation in type_map:
            return type_map[annotation]

        origin = getattr(annotation, "__origin__", None)
        args = getattr(annotation, "__args__", ())

        # Handle Optional/Union
        if origin is Union:
            non_none = [a for a in args if a is not type(None)]  # noqa: E721
            if len(non_none) == 1:
                return _map_return_annotation_to_openai_type(non_none[0])
            # Fallback for complex unions
            return "string"

        # Common containers
        if origin in (list, tuple, set):
            return "array"
        if origin is dict:
            return "object"

        # Classes and custom types
        if hasattr(annotation, "__name__"):
            return annotation.__name__

        # Fallback to string form
        return str(annotation)
    except Exception:
        return None


def extract_param_descriptions(docstring: str) -> dict[str, str]:
    """
    Extract parameter descriptions from docstring using docstring_parser.

    This replaces the fragile regex-based approach with a robust library
    that handles multiple docstring formats (Google, NumPy, Sphinx).

    Args:
        docstring: Function docstring to parse

    Returns:
        Dictionary mapping parameter names to descriptions
    """
    if not docstring:
        return {}

    try:
        parsed = docstring_parser.parse(docstring)

        # Extract parameter descriptions
        param_descriptions = {}
        for param in parsed.params:
            if param.arg_name and param.description:
                param_descriptions[param.arg_name] = param.description.strip()
            elif param.arg_name:
                param_descriptions[param.arg_name] = f"Parameter {param.arg_name}"

        return param_descriptions

    except Exception as e:
        logger.debug(f"Failed to parse docstring with docstring_parser: {e}")
        # Fallback to basic parsing if library fails
        return _fallback_param_extraction(docstring)


def _fallback_param_extraction(docstring: str) -> dict[str, str]:
    """Fallback parameter extraction for malformed docstrings."""
    param_descriptions = {}

    # Simple fallback pattern for Args: sections
    args_match = re.search(
        r"Args:(.*?)(?:Returns:|Yields:|Raises:|$)",
        docstring,
        re.DOTALL | re.IGNORECASE,
    )

    if args_match:
        args_text = args_match.group(1).strip()
        # Parse param: description lines
        param_lines = re.findall(r"^\s*(\w+):\s*(.+?)(?=\n\s*\w+:|$)", args_text, re.MULTILINE | re.DOTALL)

        for param_name, description in param_lines:
            param_descriptions[param_name.strip()] = description.strip()

    return param_descriptions


def extract_examples_from_docstring(docstring: str) -> list[ToolExample]:
    """
    Extract examples from docstring using docstring_parser.

    Args:
        docstring: Function docstring to parse

    Returns:
        List of ToolExample instances
    """
    if not docstring:
        return []

    try:
        parsed = docstring_parser.parse(docstring)
        examples = []

        # Check if there are examples in the parsed docstring
        if parsed.examples:
            for example in parsed.examples:
                if example.description:
                    # Try to parse simple examples
                    example_dict = _parse_simple_example(example.description)
                    if example_dict:
                        examples.append(ToolExample(**example_dict))

        return examples

    except Exception as e:
        logger.debug(f"Failed to parse examples from docstring: {e}")
        return []


def _parse_simple_example(example_text: str) -> dict[str, Any] | None:
    """Parse simple example text into input/output format."""
    try:
        # Look for >>> function_call pattern
        match = re.search(r">>>(.+?)\n(.+?)(?=\n>>>|\n\s*\n|\Z)", example_text, re.DOTALL)
        if match:
            input_code, output_code = match.groups()
            input_dict = _parse_function_call(input_code.strip())
            output_val = _parse_literal(output_code.strip())

            if input_dict is not None:
                return {"input": input_dict, "output": output_val}
    except Exception:
        pass

    return None


def _parse_function_call(code: str) -> dict[str, Any] | None:
    """Parse function call into argument dictionary."""
    try:
        # Handle function call format: func_name(arg1=val1, arg2=val2)
        match = re.match(r"(\w+)\((.*)\)", code.strip())
        if not match:
            return None

        func_name, args_str = match.groups()

        if not args_str.strip():
            return {}

        # Simple parsing for keyword arguments
        args_dict = {}
        for arg in args_str.split(","):
            arg = arg.strip()
            if "=" in arg:
                key, value = arg.split("=", 1)
                key = key.strip()
                value = value.strip()
                args_dict[key] = _parse_literal(value)

        return args_dict
    except Exception:
        return None


def _parse_literal(value: str) -> Any:
    """Parse a literal value from string."""
    value = value.strip()

    try:
        return ast.literal_eval(value)
    except Exception:
        return value


# === Enhanced Decorator with Method Binding Support ===


class DecoratedToolFunction:
    """
    A function wrapper that supports both direct calls and method binding.

    This class implements the descriptor protocol to properly handle method binding
    when the decorated function is used as a class method.
    """

    def __init__(
        self,
        func: Callable[P, R],
        tool_instance: Tool,
        target_agent: str | list[str] | None = None,
        retry_config: Any | None = None,
        inject_context_on_error: bool = False,
    ):
        self.func = func
        self.tool_instance = tool_instance
        self.target_agent = target_agent
        self.retry_config = retry_config
        self.inject_context_on_error = inject_context_on_error

        # Preserve function metadata
        self.__name__ = func.__name__
        self.__doc__ = func.__doc__
        self.__annotations__ = getattr(func, "__annotations__", {})
        self.__module__ = getattr(func, "__module__", None)
        self.__qualname__ = getattr(func, "__qualname__", None)

        # Store tool reference for easy access
        self._tool = tool_instance

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Call the original function directly."""
        return self.func(*args, **kwargs)

    def __get__(self, instance: Any, owner: type | None = None) -> "DecoratedToolFunction":
        """
        Descriptor protocol implementation for proper method binding.

        This enables the decorated function to work correctly when used as a class method.
        """
        if instance is not None and not inspect.ismethod(self.func):
            # Create a bound method
            bound_func = self.func.__get__(instance, owner)
            return DecoratedToolFunction(
                bound_func,
                self.tool_instance,
                self.target_agent,
                self.retry_config,
                self.inject_context_on_error,
            )
        return self

    def get(self) -> Tool:
        """Get the Tool instance from this function."""
        return self.tool_instance

    def register_with_agent(self, agent) -> None:
        """Register this tool with an agent."""
        self.tool_instance.register_with_agent(agent)

    # Preserve original function attributes for introspection
    def __getattr__(self, name: str) -> Any:
        """Delegate attribute access to the original function."""
        return getattr(self.func, name)


# === Main Decorator with Overloads ===


@overload
def tool(func: Callable[P, R]) -> "DecoratedToolFunction[P, R]": ...


@overload
def tool(
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    agent: str | list[str] | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    examples: list[ToolExample] | None = None,
    retry_config: Any | None = None,
    inject_context_on_error: bool = False,
    require_approval: bool = False,
    source_type: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
) -> "Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]": ...


def tool(
    func: Callable[P, R] | None = None,
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    agent: str | list[str] | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    examples: list[ToolExample] | None = None,
    retry_config: Any | None = None,
    inject_context_on_error: bool = False,
    require_approval: bool = False,
    source_type: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
) -> "DecoratedToolFunction[P, R] | Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]":
    """
    Decorator to create a Tool from a function with enhanced type safety and method binding.

    This decorator creates a Tool instance that can be registered with agents while
    maintaining proper type safety and method binding support. The Tool class handles
    all schema generation and OpenAI compatibility.

    Uses the global tool registry to ensure shared tool instances across all agents,
    preventing duplication and reducing memory usage.

    Args:
        func: Function to decorate (when used without parentheses)
        name: Tool name (defaults to function name)
        label: UI-friendly display label (defaults to tool name)
        description: Tool description (defaults to first line of docstring)
        agent: Target agent name(s) (optional, for targeting specific agents)
        tags: Tags for categorization
        group: Group for organization
        icon: Icon identifier for UI display
        icon_type: Icon type (heroicon, custom, provider, emoji, url)
        icon_color: Optional color for the icon (e.g., "blue", "red", "green")
        icon_variant: Icon variant (outline, solid)
        examples: Usage examples
        retry_config: Retry configuration for error handling
        inject_context_on_error: Whether to inject context on errors
        require_approval: Whether tool requires human approval before execution.
        source_type: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
            Used by the conversation timeline builder to derive sources from tool outputs.
        show_prompt_to_user: Whether human-interaction prompt events from this tool
            are promoted to users in the timeline.
        show_in_timeline: Whether this tool's container appears in the timeline.

    Returns:
        DecoratedToolFunction that maintains type safety and supports method binding

    Example:
        ```python
        @tool
        def add_numbers(x: int, y: int) -> int:
            '''Add two numbers together.

            Args:
                x: First number to add
                y: Second number to add
            '''
            return x + y

        # Works as a regular function
        result = add_numbers(5, 3)  # Returns 8

        # Also works as a tool
        tool_instance = add_numbers.get()
        ```

    Example with class methods:
        ```python
        class Calculator:
            @tool
            def multiply(self, a: float, b: float) -> float:
                '''Multiply two numbers.'''
                return a * b

        calc = Calculator()
        result = calc.multiply(2.5, 4.0)  # Works correctly with binding
        ```

    Example with approval requirement:
        ```python
        @tool(require_approval=True)
        def send_email(to: str, subject: str, body: str) -> str:
            '''Send an email to a customer.'''
            # This will require human approval before execution
            return f"Email sent to {to}"
        ```
    """

    def decorator(func: Callable[P, R]) -> "DecoratedToolFunction[P, R]":
        # Extract information from function
        func_name = name or func.__name__
        docstring = inspect.getdoc(func) or ""

        # Get description from docstring first line or parameter
        if description:
            func_description = description
        elif docstring:
            # Use docstring_parser to get clean description
            try:
                parsed = docstring_parser.parse(docstring)
                if parsed.short_description:
                    func_description = parsed.short_description
                elif parsed.long_description:
                    func_description = parsed.long_description.split("\n")[0].strip()
                else:
                    func_description = docstring.split("\n")[0].strip()
            except Exception:
                func_description = docstring.split("\n")[0].strip()
        else:
            func_description = f"Tool: {func_name}"

        # If docstring lacks an explicit returns section, append return type to description when available
        try:
            parsed_for_returns = docstring_parser.parse(docstring) if docstring else None
            has_returns_in_doc = bool(getattr(parsed_for_returns, "returns", None))
        except Exception:
            # Fallback: basic substring check
            has_returns_in_doc = "Returns:" in docstring

        if not has_returns_in_doc:
            # Determine return annotation
            return_annotation = None
            try:
                hints = get_type_hints(func)
                return_annotation = hints.get("return", inspect.signature(func).return_annotation)
            except Exception:
                try:
                    return_annotation = inspect.signature(func).return_annotation
                except Exception:
                    return_annotation = None

            return_type_str = _map_return_annotation_to_openai_type(return_annotation)
            if return_type_str:
                func_description = f"{func_description}\n\nReturns:\n- type: {return_type_str}"

        # Extract parameter descriptions and examples from docstring
        param_descriptions = extract_param_descriptions(docstring)
        docstring_examples = extract_examples_from_docstring(docstring)

        # Use provided examples or docstring examples
        tool_examples = examples or docstring_examples

        # Process approval configuration
        approval_config = _process_approval_config(require_approval, func_name)
        target_agents = _normalize_target_agents(agent)

        # Check if tool already exists in global registry
        existing_tool = global_tool_registry.get_tool(func_name)

        if existing_tool:
            # Use existing shared tool instance
            tool_instance = existing_tool
            logger.debug(f"Using existing shared tool instance '{func_name}' (ID: {tool_instance.id})")
            # Ensure approval configuration is updated when redecorating with require_approval
            # Only overwrite if a new approval_config is provided
            try:
                if approval_config is not None:
                    tool_instance.approval_config = approval_config
                    logger.debug(f"Updated approval_config for existing tool '{func_name}'")
                if source_type is not None:
                    tool_instance.source_type = source_type
                    logger.debug(f"Updated source_type for existing tool '{func_name}'")
                if show_prompt_to_user is not None:
                    tool_instance.show_prompt_to_user = show_prompt_to_user
                if show_in_timeline is not None:
                    tool_instance.show_in_timeline = show_in_timeline
                if label is not None:
                    tool_instance.label = label
                    logger.debug(f"Updated label for existing tool '{func_name}'")
            except Exception:
                # Be resilient if the existing instance doesn't expose the attribute as expected
                pass
            # Keep global target-agent mapping in sync for re-decorated tools.
            tool_instance = global_tool_registry.register_tool(tool_instance, target_agents)
        else:
            # Create new Tool instance and register it globally
            tool_instance = Tool(
                name=func_name,
                label=label,
                description=func_description,
                func=func,
                tags=tags or [],
                group=group,
                icon=icon,
                icon_type=icon_type,
                icon_color=icon_color,
                icon_variant=icon_variant,
                examples=[ex.model_dump() if hasattr(ex, "model_dump") else ex for ex in tool_examples],
                param_descriptions=param_descriptions,
                approval_config=approval_config,
                source_type=source_type,
                show_prompt_to_user=bool(show_prompt_to_user) if show_prompt_to_user is not None else False,
                show_in_timeline=bool(show_in_timeline) if show_in_timeline is not None else True,
            )

            # Register with global registry
            tool_instance = global_tool_registry.register_tool(tool_instance, target_agents)

            logger.debug(
                f"Created and registered new tool '{func_name}' (ID: {tool_instance.id}) for agents: {target_agents or 'all'}"
            )

        # Create the enhanced decorated function with method binding support
        decorated_func = DecoratedToolFunction(
            func=func,
            tool_instance=tool_instance,
            target_agent=agent,
            retry_config=retry_config,
            inject_context_on_error=inject_context_on_error,
        )

        return decorated_func

    # Handle both @tool and @tool() syntax
    if func is None:
        # Called with parentheses: @tool() or @tool(name="...")
        return decorator
    else:
        # Called without parentheses: @tool
        return decorator(func)


# === Approval Configuration Helper ===


def _process_approval_config(require_approval: bool, tool_name: str) -> Optional["ApprovalConfig"]:
    """
    Process approval configuration from decorator parameter.

    Args:
        require_approval: Boolean approval configuration
        tool_name: Name of the tool for logging

    Returns:
        ApprovalConfig instance or None if no approval required
    """
    if not require_approval:
        return None

    # Create approval config with sensible defaults
    return ApprovalConfig(
        enabled=True,
        timeout_seconds=300,  # 5 minutes default
        auto_approve_after_success=0,  # No auto-approval by default
        escalate_on_timeout=False,
        require_reason_on_denial=True,
    )


# === Convenience Functions ===


def get_tool_from_function(func: Callable) -> Tool | None:
    """Get the Tool instance from a decorated function."""
    if isinstance(func, DecoratedToolFunction):
        return func.tool_instance
    return getattr(func, "_tool", None)


def register_tool_with_agent(func: Callable, agent) -> None:
    """Register a decorated function's tool with an agent."""
    if isinstance(func, DecoratedToolFunction):
        func.register_with_agent(agent)
    else:
        tool_instance = getattr(func, "_tool", None)
        if tool_instance:
            tool_instance.register_with_agent(agent)
        else:
            raise ValueError(f"Function '{func.__name__}' is not a decorated tool. Use @tool decorator first.")


def register_tool_with_agents(func: Callable, agents: list) -> None:
    """Register a decorated function's tool with multiple agents."""
    if isinstance(func, DecoratedToolFunction):
        for agent in agents:
            func.register_with_agent(agent)
    else:
        tool_instance = getattr(func, "_tool", None)
        if tool_instance:
            for agent in agents:
                tool_instance.register_with_agent(agent)
        else:
            raise ValueError(f"Function '{func.__name__}' is not a decorated tool. Use @tool decorator first.")
