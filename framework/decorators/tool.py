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

from collections.abc import Callable
import functools
import inspect
import re
import types
from typing import (
    Any,
    Generic,
    Optional,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

try:
    from typing import ParamSpec
except ImportError:
    from typing_extensions import ParamSpec

import docstring_parser

from framework.artifacts.defaults import normalize_progress_phrases
from framework.base_client import get_client_dependencies, set_client_dependencies
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.models.core_models import RetryConfig
from framework.models.enums import RetryStrategy
from framework.registry import tool_registry
from framework.tools.auth import ToolAuth
from framework.tools.integration_dependencies import (
    ToolIntegrationDependencyInput,
    normalize_tool_integration_dependencies,
)
from framework.tools.tool import TOOL_RUNTIME_VISIBILITY_ALWAYS, Tool, ToolRuntimeVisibility

logger = get_logger()

# Modern typing for better type safety
P = ParamSpec("P")  # Captures function parameters
R = TypeVar("R")  # Captures return type
ApprovalConfigInput = bool | ApprovalConfig | dict[str, Any] | None
ClientDependenciesInput = str | list[str] | tuple[str, ...] | set[str] | None
NONE_TYPE = type(None)
_MODEL_FACING_RETURN_TYPES = {"string", "integer", "number", "boolean", "array", "object"}
_RETURN_PROSE_RE = re.compile(r"(?im)(?:^|\n)\s*returns?\b")


# === Enhanced Helper Functions ===


def _raw_docstring_description(docstring: str, func_name: str) -> str:
    first_line = docstring.split("\n", 1)[0].strip()
    return first_line or f"Tool: {func_name}"


def _flatten_union_args(args: tuple[Any, ...]) -> list[Any]:
    flattened: list[Any] = []
    for arg in args:
        origin = get_origin(arg)
        if origin is Union or origin is types.UnionType:
            flattened.extend(_flatten_union_args(get_args(arg)))
        else:
            flattened.append(arg)
    return flattened


def _docstring_documents_return(parsed_docstring: Any | None, docstring: str) -> bool:
    if getattr(parsed_docstring, "returns", None):
        return True
    narrative = (getattr(parsed_docstring, "description", None) or "").strip()
    if narrative:
        return bool(_RETURN_PROSE_RE.search(narrative))
    raw_first_line = docstring.split("\n", 1)[0].strip()
    return bool(_RETURN_PROSE_RE.search(raw_first_line))


def _should_append_return_type_suffix(
    *,
    return_type_str: str | None,
    return_documented_in_docstring: bool,
) -> bool:
    return not return_documented_in_docstring and return_type_str in _MODEL_FACING_RETURN_TYPES


def _parse_return_documentation(parsed_docstring: Any | None, docstring: str) -> bool:
    try:
        return _docstring_documents_return(parsed_docstring, docstring)
    except (AttributeError, ValueError, TypeError, RuntimeError):
        return "Returns:" in docstring or bool(_RETURN_PROSE_RE.search(docstring.split("\n", 1)[0]))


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

        origin = get_origin(annotation)
        args = get_args(annotation)

        # Handle Optional/Union for both typing.Union and PEP-604 (X | None) spellings
        if origin is Union or origin is types.UnionType:
            non_none = [arg for arg in _flatten_union_args(args) if arg is not NONE_TYPE]
            if len(non_none) == 1:
                return _map_return_annotation_to_openai_type(non_none[0])
            return None

        # Common containers. The model-facing suffix intentionally reports only
        # the top-level JSON shape; element schemas live in the result payload,
        # not in this short natural-language description.
        if origin in (list, tuple, set):
            return "array"
        if origin is dict:
            return "object"

        return None
    except (ValueError, TypeError, RuntimeError):
        return None


def extract_param_descriptions(docstring: str) -> dict[str, str]:
    """
    Extract parameter descriptions from docstring using docstring_parser.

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

        return param_descriptions

    except (ValueError, TypeError, RuntimeError) as e:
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


class DecoratedToolFunction(Generic[P, R]):
    """
    A function wrapper that supports both direct calls and method binding.

    This class implements the descriptor protocol to properly handle method binding
    when the decorated function is used as a class method.

    Attribute access is transparently forwarded to the underlying Tool instance:
    ``my_tool.timeout = 1800`` sets ``timeout`` on the Tool, not the wrapper.
    """

    _OWN_ATTRS: frozenset[str] = frozenset(
        {
            "func",
            "tool_instance",
            "target_agent",
            "retry_config",
            "_tool",
        }
    )

    def __init__(
        self,
        func: Callable[P, R],
        tool_instance: Tool,
        target_agent: str | list[str] | None = None,
        retry_config: Any | None = None,
    ):
        self.func = func
        self.tool_instance = tool_instance
        self.target_agent = target_agent
        self.retry_config = retry_config

        # `updated=()` skips the default `self.__dict__.update(func.__dict__)`
        # step, which would bypass `__setattr__` and inject any prior-decorator
        # attributes from the wrapped function straight into our `__dict__` —
        # potentially shadowing `func` / `tool_instance` / `_OWN_ATTRS`. Only
        # the standard `WRAPPER_ASSIGNMENTS` (name/qualname/doc/etc.) are
        # copied, which is what we actually want from `update_wrapper`.
        functools.update_wrapper(self, func, updated=())
        self.__signature__ = inspect.signature(func)

        # Store tool reference for easy access
        self._tool = tool_instance

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("__") or name in self._OWN_ATTRS:
            super().__setattr__(name, value)
            return
        tool_inst = self.__dict__.get("tool_instance")
        if tool_inst is not None and hasattr(tool_inst, name):
            setattr(tool_inst, name, value)
        else:
            super().__setattr__(name, value)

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
            )
        return self

    def get(self) -> Tool:
        """Get the Tool instance from this function."""
        return self.tool_instance

    def __getattr__(self, name: str) -> Any:
        """Delegate attribute access to tool instance first, then original function."""
        tool_inst = self.__dict__.get("tool_instance")
        if tool_inst is not None:
            try:
                return getattr(tool_inst, name)
            except AttributeError:
                pass
        return getattr(self.func, name)


# === Main Decorator with Overloads ===


@overload
def tool(func: Callable[P, R]) -> DecoratedToolFunction[P, R]: ...


@overload
def tool(
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    agent: str | list[str] | None = None,
    agent_role: str | list[str] | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    retry_config: Any | None = None,
    timeout: float | None = None,
    auth: ToolAuth | None = None,
    supports_async: bool = False,
    runtime_visibility: ToolRuntimeVisibility = TOOL_RUNTIME_VISIBILITY_ALWAYS,
    require_approval: ApprovalConfigInput = False,
    client_dependencies: ClientDependenciesInput = None,
    integration_dependencies: tuple[ToolIntegrationDependencyInput, ...] | list[ToolIntegrationDependencyInput] = (),
    source_type: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
    show_in_panel: bool | None = None,
    evictable: bool | None = None,
    simulation_safe: bool = False,
    progress_updates: tuple[Any, ...] | list[Any] = (),
    progress_update_interval_seconds: float = 4.0,
    randomize_progress: bool = False,
) -> Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]: ...


def tool(
    func: Callable[P, R] | None = None,
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    agent: str | list[str] | None = None,
    agent_role: str | list[str] | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    retry_config: Any | None = None,
    timeout: float | None = None,
    auth: ToolAuth | None = None,
    supports_async: bool = False,
    runtime_visibility: ToolRuntimeVisibility = TOOL_RUNTIME_VISIBILITY_ALWAYS,
    require_approval: ApprovalConfigInput = False,
    client_dependencies: ClientDependenciesInput = None,
    integration_dependencies: tuple[ToolIntegrationDependencyInput, ...] | list[ToolIntegrationDependencyInput] = (),
    source_type: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
    show_in_panel: bool | None = None,
    evictable: bool | None = None,
    simulation_safe: bool = False,
    progress_updates: tuple[Any, ...] | list[Any] = (),
    progress_update_interval_seconds: float = 4.0,
    randomize_progress: bool = False,
) -> DecoratedToolFunction[P, R] | Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]:
    """
    Decorator to create a Tool from a function.

    This decorator creates a Tool instance that can be registered with agents.

    Uses the global tool registry to ensure shared tool instances across all agents,
    preventing duplication and reducing memory usage.

    Args:
        func: Function to decorate (when used without parentheses)
        name: Tool name (defaults to function name)
        label: UI-friendly display label (defaults to tool name)
        description: Tool description (defaults to parsed docstring description)
        agent: Target agent name(s) (optional, for targeting specific agents)
        agent_role: Target agent execution role(s), e.g. "sub_agent" (optional)
        tags: Tags for categorization
        group: Group for organization
        icon: Icon identifier for UI display
        icon_type: Icon type (heroicon, custom, provider, emoji, url)
        icon_color: Optional color for the icon (e.g., "blue", "red", "green")
        icon_variant: Icon variant (outline, solid)
        retry_config: Retry configuration for error handling
        timeout: Per-tool execution timeout in seconds (overrides DEFAULT_EXECUTABLE_TIMEOUT).
        auth: Optional execution auth contract ("user", "service", or "internal").
        supports_async: Whether to expose the framework-owned blocking control for background execution.
        runtime_visibility: Whether the tool is always visible or only visible in goal-mode runs.
        require_approval: Whether tool requires user approval before execution.
        client_dependencies: Registered client singleton names this tool depends on.
        integration_dependencies: First-party provider integrations this tool can use.
        source_type: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
            Used by the conversation timeline builder to derive sources from tool outputs.
        show_prompt_to_user: Whether user-interaction prompt events from this tool
            are promoted to users in the timeline.
        show_in_timeline: Whether this tool's container appears in the timeline.
        simulation_safe: Whether the tool is side-effect-free and allowed in workflow simulations.

    Returns:
        DecoratedToolFunction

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
            # This will require user approval before execution
            return f"Email sent to {to}"
        ```
    """

    def decorator(func: Callable[P, R]) -> "DecoratedToolFunction[P, R]":
        # Extract information from function
        func_name = name or func.__name__
        docstring = inspect.getdoc(func) or ""

        parsed_docstring = None

        # Get description from explicit metadata or the docstring's parsed
        # narrative. ``docstring_parser`` keeps Args/Returns/etc. in structured
        # metadata and exposes the model-facing summary plus long description
        # through ``Docstring.description``.
        if description:
            func_description = description
        elif docstring:
            try:
                parsed_docstring = docstring_parser.parse(docstring)
                func_description = (parsed_docstring.description or "").strip()
                if not func_description:
                    func_description = (parsed_docstring.short_description or "").strip()
                if not func_description:
                    func_description = _raw_docstring_description(docstring, func_name)
            except (ValueError, TypeError, RuntimeError):
                func_description = _raw_docstring_description(docstring, func_name)
        else:
            func_description = f"Tool: {func_name}"

        # If docstring lacks an explicit returns section, append return type to description when available
        try:
            if docstring and parsed_docstring is None:
                parsed_docstring = docstring_parser.parse(docstring)
            return_documented_in_docstring = _parse_return_documentation(parsed_docstring, docstring)
        except (AttributeError, ValueError, TypeError, RuntimeError):
            # Fallback: basic substring check
            return_documented_in_docstring = "Returns:" in docstring or bool(
                _RETURN_PROSE_RE.search(docstring.split("\n", 1)[0])
            )

        if not return_documented_in_docstring:
            # Determine return annotation
            return_annotation = None
            try:
                hints = get_type_hints(func)
                return_annotation = hints.get("return", inspect.signature(func).return_annotation)
            except (AttributeError, NameError, ValueError, TypeError, RuntimeError):
                try:
                    return_annotation = inspect.signature(func).return_annotation
                except (AttributeError, ValueError, TypeError, RuntimeError):
                    return_annotation = None

            return_type_str = _map_return_annotation_to_openai_type(return_annotation)
            if _should_append_return_type_suffix(
                return_type_str=return_type_str,
                return_documented_in_docstring=return_documented_in_docstring,
            ):
                func_description = f"{func_description}\n\nReturn type: {return_type_str}"

        # Extract parameter descriptions from docstring
        param_descriptions = extract_param_descriptions(docstring)

        # Process approval configuration
        approval_config = _process_approval_config(require_approval, func_name)
        retry_kwargs = _process_retry_config(retry_config, func_name)
        validated_tags = _validate_tool_tags(tags, tool_name=func_name)
        tool_extra_kwargs: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        declared_client_dependencies = set_client_dependencies(func, client_dependencies or ())
        declared_integration_dependencies = normalize_tool_integration_dependencies(
            integration_dependencies,
            owner_label=f"Tool {func_name!r}",
        )
        from framework.content_layout import validate_agent_names

        target_agents = validate_agent_names(agent, field_name="agent", allow_single=True) or None
        from framework.registry import validate_tool_agent_roles

        target_agent_roles = validate_tool_agent_roles(agent_role)

        # Check if tool already exists in global registry
        existing_tool = tool_registry.get_tool(func_name)

        if existing_tool:
            _ensure_duplicate_tool_is_idempotent(existing_tool, func, func_name)
            # Use existing shared tool instance
            tool_instance = existing_tool
            logger.debug(f"Using existing shared tool instance '{func_name}' (ID: {tool_instance.id})")
            # Same-identity hot reload intentionally refreshes to the latest decorator contract.
            tool_instance.refresh_function_contract(
                func=func,
                description=func_description,
                param_descriptions=param_descriptions,
            )
            # Ensure approval configuration is updated when redecorating with require_approval
            # Only overwrite if a new approval_config is provided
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
            if show_in_panel is not None:
                tool_instance.show_in_panel = show_in_panel
            if evictable is not None:
                tool_instance.evictable = evictable
            tool_instance.simulation_safe = bool(simulation_safe)
            if label is not None:
                tool_instance.label = label
                logger.debug(f"Updated label for existing tool '{func_name}'")
            if timeout is not None:
                tool_instance.timeout = timeout
                logger.debug(f"Updated timeout for existing tool '{func_name}'")
            if retry_kwargs:
                try:
                    _apply_retry_kwargs(tool_instance, retry_kwargs)
                    logger.debug(f"Updated retry_config for existing tool '{func_name}'")
                except (ValueError, TypeError, RuntimeError) as e:
                    logger.warning(f"Failed to refresh retry_config for existing tool '{func_name}': {e}")
            if declared_client_dependencies:
                set_client_dependencies(tool_instance, declared_client_dependencies)
            tool_instance.integration_dependencies = declared_integration_dependencies
            tool_instance.configure_execution_policy(auth=auth, supports_async=supports_async)
            tool_instance.configure_runtime_visibility(runtime_visibility)
            if progress_updates:
                normalized_progress_updates = normalize_progress_phrases(
                    progress_updates, owner_label=f"Tool {func_name!r}"
                )
                try:
                    tool_instance.progress_updates = normalized_progress_updates
                    tool_instance.progress_update_interval_seconds = float(progress_update_interval_seconds)
                    tool_instance.randomize_progress = bool(randomize_progress)
                except AttributeError:
                    # Validation errors from ``normalize_progress_phrases`` are not caught:
                    # malformed ``progress_updates=`` must fail re-decoration just like
                    # first decoration. Attribute drift on an old instance remains harmless.
                    pass
            # Keep global target-agent mapping in sync for re-decorated tools.
            tool_instance = tool_registry.register_tool(tool_instance, target_agents, target_agent_roles)
        else:
            # Create new Tool instance and register it globally
            tool_instance = Tool(
                name=func_name,
                label=label,
                description=func_description,
                func=func,
                tags=validated_tags,
                group=group,
                icon=icon,
                icon_type=icon_type,
                icon_color=icon_color,
                icon_variant=icon_variant,
                param_descriptions=param_descriptions,
                approval_config=approval_config,
                source_type=source_type,
                show_prompt_to_user=bool(show_prompt_to_user) if show_prompt_to_user is not None else False,
                show_in_timeline=bool(show_in_timeline) if show_in_timeline is not None else True,
                show_in_panel=bool(show_in_panel) if show_in_panel is not None else False,
                evictable=bool(evictable) if evictable is not None else False,
                client_dependencies=declared_client_dependencies,
                integration_dependencies=declared_integration_dependencies,
                auth=auth,
                supports_async=supports_async,
                runtime_visibility=runtime_visibility,
                simulation_safe=bool(simulation_safe),
                progress_updates=progress_updates,
                progress_update_interval_seconds=progress_update_interval_seconds,
                randomize_progress=randomize_progress,
                **retry_kwargs,
                **tool_extra_kwargs,
            )

            # Register with global registry
            tool_instance = tool_registry.register_tool(tool_instance, target_agents, target_agent_roles)

            logger.debug(
                f"Created and registered new tool '{func_name}' "
                f"(ID: {tool_instance.id}) for agents: {target_agents or sorted(target_agent_roles) or 'all'}"
            )

        # Create the enhanced decorated function with method binding support
        decorated_func = DecoratedToolFunction(
            func=func,
            tool_instance=tool_instance,
            target_agent=agent,
            retry_config=retry_config,
        )
        if get_client_dependencies(tool_instance):
            set_client_dependencies(decorated_func, get_client_dependencies(tool_instance))

        return decorated_func

    # Handle both @tool and @tool() syntax
    if func is None:
        # Called with parentheses: @tool() or @tool(name="...")
        return decorator
    else:
        # Called without parentheses: @tool
        return decorator(func)


# === Approval Configuration Helper ===


def _process_approval_config(require_approval: ApprovalConfigInput, tool_name: str) -> Optional["ApprovalConfig"]:
    """
    Process approval configuration from decorator parameter.

    Args:
        require_approval: Boolean, dict, or ApprovalConfig approval configuration
        tool_name: Name of the tool for logging

    Returns:
        ApprovalConfig instance or None if no approval required
    """
    if require_approval is None or require_approval is False:
        return None

    if isinstance(require_approval, ApprovalConfig):
        return require_approval

    if isinstance(require_approval, dict):
        try:
            return ApprovalConfig(**require_approval)
        except ValueError as exc:
            raise ValueError(f"Invalid approval configuration for tool {tool_name!r}: {exc}") from exc

    if require_approval is not True:
        raise TypeError(
            f"require_approval for tool {tool_name!r} must be bool, ApprovalConfig, dict, or None; "
            f"got {type(require_approval).__name__}"
        )

    # Create approval config with sensible defaults
    return ApprovalConfig(
        enabled=True,
        timeout_seconds=300,  # 5 minutes default
        escalate_on_timeout=False,
    )


def _validate_tool_tags(tags: list[str] | None, *, tool_name: str) -> list[str]:
    if tags is None:
        return []
    if not isinstance(tags, list):
        raise TypeError(f"Tool {tool_name!r} tags must be a list of strings")
    validated: list[str] = []
    seen: set[str] = set()
    for index, tag in enumerate(tags):
        if not isinstance(tag, str):
            raise TypeError(f"Tool {tool_name!r} tags[{index}] must be a string")
        if not tag:
            raise ValueError(f"Tool {tool_name!r} tags[{index}] cannot be blank")
        if tag != tag.strip():
            raise ValueError(f"Tool {tool_name!r} tags[{index}] cannot contain leading or trailing whitespace")
        if tag in seen:
            raise ValueError(f"Tool {tool_name!r} tags contains duplicate value {tag!r}")
        seen.add(tag)
        validated.append(tag)
    return validated


def _process_retry_config(retry_config: Any | None, tool_name: str) -> dict[str, Any]:
    """Normalize decorator retry_config into Tool constructor kwargs."""
    if retry_config is None:
        return {}

    if isinstance(retry_config, RetryConfig):
        return {
            "retry_strategy": retry_config.strategy,
            "max_retries": retry_config.max_retries,
            "retry_delay": retry_config.delay,
            "backoff_factor": retry_config.backoff_factor,
            "retry_on_exceptions": retry_config.retry_on_exceptions,
            "max_retry_time": retry_config.max_retry_time,
        }

    if isinstance(retry_config, dict):
        strategy = retry_config.get("retry_strategy", retry_config.get("strategy", RetryStrategy.NONE))
        if isinstance(strategy, str):
            strategy = RetryStrategy(strategy)
        return {
            "retry_strategy": strategy,
            "max_retries": retry_config.get("max_retries", 3),
            "retry_delay": retry_config.get("retry_delay", retry_config.get("delay", 0.5)),
            "backoff_factor": retry_config.get("backoff_factor", 2.0),
            "retry_on_exceptions": retry_config.get("retry_on_exceptions"),
            "max_retry_time": retry_config.get("max_retry_time"),
        }

    raise TypeError(
        f"retry_config for tool {tool_name!r} must be framework.models.core_models.RetryConfig, "
        f"dict, or None; got {type(retry_config).__name__}"
    )


def _apply_retry_kwargs(tool_instance: Tool, retry_kwargs: dict[str, Any]) -> None:
    for attr, value in retry_kwargs.items():
        setattr(tool_instance, attr, value)
    tool_instance._retry_config = tool_instance._setup_retry_config()


def _ensure_duplicate_tool_is_idempotent(existing_tool: Tool, func: Callable[..., Any], tool_name: str) -> None:
    """Allow hot-reload re-imports of the same function, but fail duplicate names."""
    existing_func = getattr(existing_tool, "func", None)
    if existing_func is None or existing_func is func:
        return

    existing_identity = (getattr(existing_func, "__module__", None), getattr(existing_func, "__qualname__", None))
    new_identity = (getattr(func, "__module__", None), getattr(func, "__qualname__", None))
    if existing_identity == new_identity:
        existing_tool.func = func
        return

    raise ValueError(
        f"Duplicate @tool registration for name {tool_name!r}: already registered by "
        f"{existing_identity[0]}.{existing_identity[1]}, cannot also register "
        f"{new_identity[0]}.{new_identity[1]}. Rename one tool explicitly."
    )
