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
from typing import (
    Any,
    Generic,
    Optional,
    ParamSpec,
    TypeVar,
    overload,
)

import docstring_parser

from framework.artifacts.defaults import normalize_progress_phrases
from framework.artifacts.type_names import validate_required_artifact_types
from framework.base_client import get_client_dependencies, set_client_dependencies
from framework.exceptions import MalformedSchemaError
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.models.core_models import RetryConfig
from framework.models.enums import RetryStrategy
from framework.registry import tool_registry
from framework.skills.validation import validate_required_skill_names
from framework.tools.auth import ToolAuth
from framework.tools.integration_dependencies import (
    ToolIntegrationDependencyInput,
    normalize_tool_integration_dependencies,
)
from framework.tools.tool import (
    TOOL_RUNTIME_VISIBILITY_ALWAYS,
    PreApprovalCheck,
    Tool,
    ToolResultCacheMode,
    ToolRuntimeVisibility,
)

logger = get_logger()

# Modern typing for better type safety
P = ParamSpec("P")  # Captures function parameters
R = TypeVar("R")  # Captures return type
ApprovalConfigInput = bool | ApprovalConfig | dict[str, Any] | None
ClientDependenciesInput = str | list[str] | tuple[str, ...] | set[str] | None


# === Enhanced Helper Functions ===


def _raw_docstring_description(docstring: str, func_name: str) -> str:
    first_line = docstring.split("\n", 1)[0].strip()
    return first_line or f"Tool: {func_name}"


_DOCSTRING_ARGS_SECTION = re.compile(r"^Args:\s*$", re.MULTILINE)


def extract_param_descriptions(docstring: str, *, tool_name: str) -> dict[str, str]:
    """Return the Google-style ``Args:`` descriptions that become provider-facing parameter descriptions.

    Raises:
        MalformedSchemaError: The docstring has an ``Args:`` section but no parameter parses from it.
            ``docstring_parser`` reads a docstring that opens with ``Args:`` (no summary line) as reST with no
            parameters, which silently removed every parameter description from the tool schema.
    """
    if not docstring:
        return {}
    params = docstring_parser.parse(docstring).params
    if not params and _DOCSTRING_ARGS_SECTION.search(docstring):
        raise MalformedSchemaError(
            f"Tool '{tool_name}' docstring has an Args section that parses to no parameters; "
            "start the docstring with a summary line before Args."
        )
    return {param.arg_name: param.description.strip() for param in params if param.arg_name and param.description}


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
            "retry_config",
            "_tool",
        }
    )

    def __init__(
        self,
        func: Callable[P, R],
        tool_instance: Tool,
        retry_config: Any | None = None,
    ):
        self.func = func
        self.tool_instance = tool_instance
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
    requires_sub_agents: bool = False,
    required_artifacts: tuple[str, ...] = (),
    required_skills: tuple[str, ...] = (),
    requires_background_run: bool = False,
    require_approval: ApprovalConfigInput = False,
    pre_approval_check: PreApprovalCheck | None = None,
    approval_condition: str | None = None,
    automated_runs: bool = True,
    client_dependencies: ClientDependenciesInput = None,
    integration_dependencies: tuple[ToolIntegrationDependencyInput, ...] | list[ToolIntegrationDependencyInput] = (),
    timeline_source: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
    show_in_panel: bool | None = None,
    evictable: bool | None = None,
    cache: ToolResultCacheMode = "never",
    progress_updates: tuple[Any, ...] | list[Any] = (),
    progress_update_interval_seconds: float = 4.0,
    randomize_progress: bool = False,
    argument_validator: Callable[[dict[str, Any]], object] | None = None,
) -> Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]: ...


def tool(
    func: Callable[P, R] | None = None,
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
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
    requires_sub_agents: bool = False,
    required_artifacts: tuple[str, ...] = (),
    required_skills: tuple[str, ...] = (),
    requires_background_run: bool = False,
    require_approval: ApprovalConfigInput = False,
    pre_approval_check: PreApprovalCheck | None = None,
    approval_condition: str | None = None,
    automated_runs: bool = True,
    client_dependencies: ClientDependenciesInput = None,
    integration_dependencies: tuple[ToolIntegrationDependencyInput, ...] | list[ToolIntegrationDependencyInput] = (),
    timeline_source: str | None = None,
    show_prompt_to_user: bool | None = None,
    show_in_timeline: bool | None = None,
    show_in_panel: bool | None = None,
    evictable: bool | None = None,
    cache: ToolResultCacheMode = "never",
    progress_updates: tuple[Any, ...] | list[Any] = (),
    progress_update_interval_seconds: float = 4.0,
    randomize_progress: bool = False,
    argument_validator: Callable[[dict[str, Any]], object] | None = None,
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
        runtime_visibility: Whether the tool is always visible, goal-mode only, or direct-run only.
        requires_sub_agents: Whether the tool only acts on sub-agents the calling agent delegates to, so
            an agent with no sub-agents is never offered it.
        required_artifacts: Artifact types the tool produces. The tool is offered and callable only in runs
            where every one is assigned to the agent and runtime-enabled, and tenant convergence grants them
            alongside the tool's system-default assignment.
        required_skills: Skills that teach the tool's workflow. A run that offers the tool includes them (and
            ``load_skill``) through the resource dependency graph, without persisting skill assignments.
        requires_background_run: Whether the tool only works inside a background (non-blocking) delegated run,
            so it is offered only there. An agent that inherits its parent's tools still holds its own
            assignment of such a tool, checked against its own agent id.
        require_approval: Whether tool requires user approval before execution.
        pre_approval_check: Async check run with the call's typed arguments and runtime before any approval is
            requested. Raise a typed ToolError from it to fail a call that would fail anyway, with no approval card.
        approval_condition: When a call needs approval although the tool declares none (its pre_approval_check
            returns RequiredApproval), in plain words. Published in the agent manifest for authoring.
        automated_runs: False keeps the tool out of automated (unattended workflow) runs.
        client_dependencies: Registered client singleton names this tool depends on.
        integration_dependencies: First-party provider integrations this tool can use.
        timeline_source: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
            Used by the conversation timeline builder to derive sources from tool outputs.
        show_prompt_to_user: Whether user-interaction prompt events from this tool
            are promoted to users in the timeline.
        show_in_timeline: Whether this tool's container appears in the timeline.
        cache: Whether result caching is disabled, size-thresholded, or unconditional.
        argument_validator: Pure pre-I/O argument check the tool body runs first. Eval-environment mocks run it in
            place of the body, so a mocked call rejects arguments with the live tool's own error.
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

        # Extract parameter descriptions from docstring
        param_descriptions = extract_param_descriptions(docstring, tool_name=func_name)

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
        # Check if tool already exists in global registry
        existing_tool = tool_registry.get_tool(func_name)

        if existing_tool:
            _ensure_duplicate_tool_is_idempotent(existing_tool, func, func_name)
            # Use existing shared tool instance
            tool_instance = existing_tool
            tool_instance.strict_runtime_contract = True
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
            tool_instance.pre_approval_check = pre_approval_check
            if timeline_source is not None:
                tool_instance.timeline_source = timeline_source
                logger.debug(f"Updated timeline_source for existing tool '{func_name}'")
            if show_prompt_to_user is not None:
                tool_instance.show_prompt_to_user = show_prompt_to_user
            if show_in_timeline is not None:
                tool_instance.show_in_timeline = show_in_timeline
            if show_in_panel is not None:
                tool_instance.show_in_panel = show_in_panel
            if evictable is not None:
                tool_instance.evictable = evictable
            tool_instance.configure_result_cache(cache)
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
            tool_instance.requires_sub_agents = requires_sub_agents
            tool_instance.required_artifacts = frozenset(
                validate_required_artifact_types(list(required_artifacts), owner_label=f"Tool {func_name!r}")
            )
            tool_instance.required_skills = frozenset(
                validate_required_skill_names(list(required_skills), max_count=None)
            )
            tool_instance.requires_background_run = requires_background_run
            tool_instance.configure_unattended_contract(
                approval_condition=approval_condition, automated_runs=automated_runs
            )
            tool_instance.argument_validator = argument_validator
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
            tool_instance = tool_registry.register_tool(tool_instance)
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
                pre_approval_check=pre_approval_check,
                timeline_source=timeline_source,
                show_prompt_to_user=bool(show_prompt_to_user) if show_prompt_to_user is not None else False,
                show_in_timeline=bool(show_in_timeline) if show_in_timeline is not None else True,
                show_in_panel=bool(show_in_panel) if show_in_panel is not None else False,
                evictable=bool(evictable) if evictable is not None else False,
                cache=cache,
                client_dependencies=declared_client_dependencies,
                integration_dependencies=declared_integration_dependencies,
                auth=auth,
                supports_async=supports_async,
                runtime_visibility=runtime_visibility,
                requires_sub_agents=requires_sub_agents,
                required_artifacts=required_artifacts,
                required_skills=required_skills,
                requires_background_run=requires_background_run,
                approval_condition=approval_condition,
                automated_runs=automated_runs,
                progress_updates=progress_updates,
                progress_update_interval_seconds=progress_update_interval_seconds,
                randomize_progress=randomize_progress,
                argument_validator=argument_validator,
                strict_runtime_contract=True,
                **retry_kwargs,
                **tool_extra_kwargs,
            )

            # Register with global registry
            tool_instance = tool_registry.register_tool(tool_instance)

            logger.debug(f"Created and registered new tool '{func_name}' (ID: {tool_instance.id})")

        # Create the enhanced decorated function with method binding support
        decorated_func = DecoratedToolFunction(
            func=func,
            tool_instance=tool_instance,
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

    return ApprovalConfig(enabled=True)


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
