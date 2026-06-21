"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, OpenAI integration, and secure execution.
"""

import ast
import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
import contextlib
import contextvars
import copy
from dataclasses import replace
from datetime import datetime
from functools import cached_property
import inspect
import json
import math
import os
import time
from typing import Any, Literal, Optional, Protocol, TypeGuard, cast, get_type_hints, runtime_checkable
import uuid

from framework.artifacts.defaults import normalize_progress_phrases
from framework.base_client import get_client, set_client_dependencies
from framework.cancellation import OperationCancelled, await_with_cancellation
from framework.context.tool_context import (
    apply_tool_approval_policy,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    get_agent_name,
    get_user_id,
)
from framework.database.connection import get_current_tenant
from framework.exceptions import (
    ToolError,
    ToolExecutionError,
    ToolValidationError,
)
from framework.llm.retry_manager import RetryManager
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalRequest,
    ApprovalStatus,
)
from framework.models.enums import ExecutionType, RetryStrategy
from framework.models.executable import (
    USER_INTERACTION_EVENT_TYPES,
    Event,
    EventMetadata,
    EventType,
    Executable,
    ExecutionContext,
    progress_delta_event,
)
from framework.security.redaction import redact_text, redact_value
from framework.services.approval_manager import get_approval_manager
from framework.tools.auth import ToolAuth, validate_tool_execution_policy
from framework.tools.clean_validation import (
    create_model_from_openai_schema,
    create_model_from_signature,
    get_parameter_schema_clean,
    parse_tool_input_to_args,
    validate_parameters_clean,
)
from framework.tools.parameter_type_hints import build_parameter_type_hints
from framework.tools.progress import (
    DeclarativeProgressEmitter,
    ToolProgress,
    get_live_stream_content_type,
    persist_live_stream_delta,
)
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.tools.secure_executor import SecureExecutor
from framework.tools.tool_pool import get_sandbox_tool_executor, get_tool_executor
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()
ToolRuntimeVisibility = Literal["always", "goal_mode"]
TOOL_RUNTIME_VISIBILITY_ALWAYS = "always"
TOOL_RUNTIME_VISIBILITY_GOAL_MODE = "goal_mode"
TOOL_RUNTIME_VISIBILITY_VALUES = frozenset({TOOL_RUNTIME_VISIBILITY_ALWAYS, TOOL_RUNTIME_VISIBILITY_GOAL_MODE})


class _Sentinel:
    """Sentinel type to distinguish 'not provided' from None."""


_UNSET = _Sentinel()


FRAMEWORK_INJECTED_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "conversation_history",
        "call_id",
        "parent_call_id",
        "root_call_id",
        "user_id",
        "verbose",
        "cancellation_token",
        "credentials",
    }
)
RESERVED_TOOL_EXECUTION_PARAM_NAMES: frozenset[str] = frozenset({"blocking"})
FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES: frozenset[str] = (
    FRAMEWORK_INJECTED_PARAM_NAMES | RESERVED_TOOL_EXECUTION_PARAM_NAMES
)

# Events that suspend the tool async-generator timeout while the tool waits for a user
# interaction (approval / question). Allocated once at module scope to avoid re-creating
# the frozenset on every _emit_result_events invocation.
_INTERACTION_TIMEOUT_SUSPEND_START_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.QUESTION_REQUIRED,
    }
)

_INTERACTION_TIMEOUT_SUSPEND_END_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_BYPASSED,
        EventType.QUESTION_ANSWERED,
        EventType.QUESTION_TIMEOUT,
    }
)
MAX_TOOL_EVENT_CONTENT_CHARS = int(os.getenv("AGENTFLOW_TOOL_EVENT_MAX_CHARS", "262144"))


class _ClientBoundedToolResult(dict):
    """Dict-shaped public preview that keeps the full value for internal cache/history paths.

    Invariant: the full payload rides on the ``_unbounded_tool_result``
    instance attribute, NOT in the dict body, and is recovered downstream
    by ``result_summarizers._unbounded_result`` via ``getattr``. Because a
    plain ``dict(...)`` / ``{**copy}`` of this object yields a real ``dict``
    that silently drops the attribute, any code on the path between here and
    ``cache_large_result`` must pass this object through by reference and
    never shallow-copy it into a bare dict, or large results stop caching.
    """

    def __init__(self, preview_payload: dict[str, Any], unbounded_result: Any) -> None:
        super().__init__(preview_payload)
        self._unbounded_tool_result = unbounded_result


# Worst-case characters a single source character can expand to in a compact
# JSON string body: a control char escaped as ``\uXXXX``. Used to derive a
# cheap upper bound on the encoded length of a ``str`` without encoding it.
_JSON_STR_MAX_CHAR_EXPANSION = 6


def _definitely_within_cap(value: Any) -> bool:
    """True only when ``value``'s compact-JSON length is provably <= the cap.

    Streaming token deltas are almost always a short ``str`` (or a JSON
    scalar) that cannot approach ``MAX_TOOL_EVENT_CONTENT_CHARS``. For those
    we can bound the encoded size from a cheap ``len`` without walking the
    value or running a full ``json.dumps`` purely to length-check it.

    The bound is intentionally conservative: it never reports ``True`` for a
    value whose encoded form could exceed the cap, so the truncation branch
    is preserved exactly for genuinely large content.
    """
    if value is None or isinstance(value, (bool, int)):
        # Compact JSON for these contains no escaping, so the decimal/repr
        # length is an exact upper bound (matters only for pathological ints).
        return len(str(value)) <= MAX_TOOL_EVENT_CONTENT_CHARS
    if isinstance(value, float):
        return math.isfinite(value) and len(str(value)) <= MAX_TOOL_EVENT_CONTENT_CHARS
    if isinstance(value, str):
        # Every source char expands to at most ``\uXXXX`` plus the two
        # surrounding quotes; if even that worst case fits, the real
        # encoding does too.
        return len(value) * _JSON_STR_MAX_CHAR_EXPANSION + 2 <= MAX_TOOL_EVENT_CONTENT_CHARS
    return False


def _bounded_tool_result_to_jsonable(value: Any) -> Any:
    if _definitely_within_cap(value):
        return tool_result_to_jsonable(value)
    jsonable = tool_result_to_jsonable(value)
    try:
        encoded = json.dumps(jsonable, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        encoded = str(jsonable)
    if len(encoded) <= MAX_TOOL_EVENT_CONTENT_CHARS:
        return jsonable
    preview_payload = {
        "truncated": True,
        "original_type": type(jsonable).__name__,
        "preview": encoded[:MAX_TOOL_EVENT_CONTENT_CHARS],
        "omitted_chars": len(encoded) - MAX_TOOL_EVENT_CONTENT_CHARS,
    }
    return _ClientBoundedToolResult(preview_payload, jsonable)


def _reserved_param_error(tool_name: str, param_name: str) -> ValueError:
    return ValueError(f"Tool {tool_name!r} parameter {param_name!r} is reserved for framework execution control")


def _validate_schema_has_no_reserved_params(tool_name: str, schema: dict[str, Any]) -> None:
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
            if param_name in properties:
                raise _reserved_param_error(tool_name, param_name)
    required = schema.get("required")
    if isinstance(required, list):
        for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
            if param_name in required:
                raise _reserved_param_error(tool_name, param_name)


def _validate_model_has_no_reserved_params(tool_name: str, schema: Any) -> None:
    model_fields = getattr(schema, "model_fields", None)
    if not isinstance(model_fields, Mapping):
        return
    for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
        if param_name in model_fields:
            raise _reserved_param_error(tool_name, param_name)


def _validate_function_code_has_no_reserved_params(tool_name: str, code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        explicit_params = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        for arg in explicit_params:
            if arg.arg in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
                raise _reserved_param_error(tool_name, arg.arg)
        return


def _strip_framework_injected_params_from_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Remove hidden framework kwargs from a caller-provided tool argument schema."""
    stripped = copy.deepcopy(schema)
    properties = stripped.get("properties")
    if isinstance(properties, dict):
        for param_name in FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES:
            properties.pop(param_name, None)
    required = stripped.get("required")
    if isinstance(required, list):
        stripped["required"] = [name for name in required if name not in FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES]
    return stripped


@runtime_checkable
class _AsyncCloseable(Protocol):
    def aclose(self) -> Awaitable[None]: ...


def _is_async_iterable_result(result: Any) -> TypeGuard[AsyncIterable[Any]]:
    return hasattr(result, "__aiter__")


async def _next_event(iterator: AsyncIterator[Event]) -> Event:
    return await iterator.__anext__()


class Tool(Executable):
    """
    Tool class that wraps functions for execution with schema generation and OpenAI integration.

    This class provides tool-specific functionality:
    - Function wrapping and execution
    - Enhanced schema generation with rich type information
    - OpenAI function calling format
    - Tool registration with agents
    - Parameter validation and parsing
    - Retry logic and error handling
    - Secure execution with WASM sandboxing

    Return Type Contract:
        Tools may return any of these types:
        - JSON-serializable value (dict, list, str, int, float, bool, None)
        - AsyncGenerator/AsyncIterator yielding JSON-serializable values (for streaming)
        - AsyncGenerator yielding Event objects (forwarded directly as typed events)
        - Pydantic BaseModel (automatically serialized via model_dump)

        All returns are serialized via tool_result_to_jsonable() before
        being emitted as Event.delta content.

        ``ToolProgress`` chunks yielded from an async generator are persisted
        as live inline progress while the tool request is still running.
        ``show_in_panel`` only controls whether a sidebar panel opens.
    """

    # Default icon for all tools
    _default_icon = "beaker"

    def __init__(
        self,
        name: str,
        description: str,
        label: str | None = None,
        func: Callable[..., Any] | None = None,
        function_code: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        param_descriptions: dict[str, str] | None = None,
        # Security options
        secure_execution: bool = True,
        sandbox_mode: str = "auto",
        execution_timeout: float = 10.0,
        # Retry configuration
        retry_strategy: RetryStrategy = RetryStrategy.NONE,
        max_retries: int = 3,
        retry_delay: float = 0.5,
        backoff_factor: float = 2.0,
        retry_on_exceptions: list[type[Exception]] | None = None,
        max_retry_time: float | None = None,
        # Approval configuration
        approval_config: Optional["ApprovalConfig"] = None,
        # Source type for UI sidebar derivation
        source_type: str | None = None,
        # Promote user-interaction prompts from this tool to users
        show_prompt_to_user: bool = False,
        # Control visibility of this tool's container in the timeline
        show_in_timeline: bool = True,
        # Auto-open this tool's display in the sidebar panel on execution
        show_in_panel: bool = False,
        # Whether stale payloads from this tool are evicted from in-memory history.
        evictable: bool = False,
        # Stored credentials for user-created tools. Never exposed in schemas or API responses.
        credentials: dict[str, Any] | None = None,
        # Registered client singleton names this tool depends on.
        client_dependencies: list[str] | tuple[str, ...] | set[str] | None = None,
        # Optional metadata for tools that call an LLM internally.
        llm_usage: dict[str, Any] | None = None,
        # Developer-facing execution policy.
        auth: ToolAuth | None = None,
        supports_async: bool = False,
        runtime_visibility: ToolRuntimeVisibility = TOOL_RUNTIME_VISIBILITY_ALWAYS,
        # Declarative inline progress copy — auto-rotated on a background timer.
        progress_updates: "tuple[Any, ...] | list[Any]" = (),
        progress_update_interval_seconds: float = 4.0,
        randomize_progress: bool = False,
        **kwargs,
    ):
        """
        Initialize a Tool with a function to wrap.

        Args:
            name: Tool name
            label: UI-friendly display label (defaults to name)
            description: Tool description
            func: Function to wrap (sync or async)
            function_code: Source code for secure execution (optional)
            tags: Tags for categorization
            group: Group for organization
            icon: Icon identifier for UI display
            icon_type: Icon type (heroicon, custom, provider, emoji, url)
            icon_color: Optional color for the icon (e.g., "blue", "red", "green")
            icon_variant: Icon variant (outline, solid)
            animation_type: Optional animation type for the icon
            param_descriptions: Parameter descriptions for schema generation
            secure_execution: Whether to use secure sandboxed execution
            sandbox_mode: Secure executor mode ("auto", "wasm", or "restricted")
            execution_timeout: Timeout for secure execution
            retry_strategy: Retry strategy (NONE, FIXED, EXPONENTIAL)
            max_retries: Maximum number of retry attempts
            retry_delay: Initial delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: Specific exceptions that trigger retries
            max_retry_time: Maximum total time to spend retrying
            approval_config: Configuration for user approval requirements
            source_type: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
                Used by the conversation timeline builder to derive sources from tool outputs.
            show_prompt_to_user: Whether user-interaction prompt events from this tool
                are promoted to users in the timeline.
            show_in_timeline: Whether this tool's container appears in the timeline.
            **kwargs: Additional arguments passed to Executable
        """
        # Extract tool-specific kwargs before passing to parent
        provided_schema = kwargs.pop("args_schema", None)

        # Initialize Executable with shared functionality
        super().__init__(name=name, description=description, icon=icon, icon_type=icon_type, **kwargs)

        # Generate unique ID for this tool
        self._id = str(uuid.uuid4())
        self.version: int = 1
        self.updated_at: datetime | None = None

        # Tool-specific attributes
        self.func = func
        self.function_code = function_code
        self.label = label
        self.persistent_metadata: dict[str, Any] = {}
        self.persistent_tool_type: str | None = None
        self.tags = tags or []
        self.group = group
        self.icon_color = icon_color
        self.icon_variant = icon_variant
        self.animation_type = animation_type
        self.param_descriptions = param_descriptions or {}

        # Security configuration
        if sandbox_mode not in {"auto", "wasm", "restricted"}:
            raise ValueError(f"Tool {name!r} sandbox_mode must be 'auto', 'wasm', or 'restricted'")
        self.secure_execution = secure_execution
        self.sandbox_mode = sandbox_mode
        self.execution_timeout = execution_timeout
        self._secure_executor = None

        # Retry configuration
        self.retry_strategy = retry_strategy
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.backoff_factor = backoff_factor
        self.retry_on_exceptions = retry_on_exceptions
        self.max_retry_time = max_retry_time

        # Approval configuration
        self.approval_config = approval_config

        # Source type for UI sidebar derivation (e.g., "emails", "meetings", "web")
        self.source_type = source_type

        self.show_prompt_to_user = show_prompt_to_user
        self.show_in_timeline = show_in_timeline
        self.show_in_panel = show_in_panel
        self.evictable = evictable
        self.auth: ToolAuth | None = None
        self.supports_async = False
        self.configure_execution_policy(auth=auth, supports_async=supports_async)
        self.configure_runtime_visibility(runtime_visibility)
        self.credentials = copy.deepcopy(credentials) if credentials is not None else None
        self.llm_usage = copy.deepcopy(llm_usage) if llm_usage is not None else None
        self.client_dependencies: tuple[str, ...] = ()
        set_client_dependencies(self, client_dependencies or ())

        # Declarative progress copy — normalized to ``ProgressPhrase`` once at
        # construction. The decorator may pass tuples/dicts for convenience.
        self.progress_updates = normalize_progress_phrases(progress_updates, owner_label=f"Tool {name!r}")
        if progress_update_interval_seconds <= 0:
            raise ValueError(
                f"Tool {name!r} progress_update_interval_seconds must be greater than zero; "
                f"got {progress_update_interval_seconds!r}"
            )
        self.progress_update_interval_seconds = float(progress_update_interval_seconds)
        self.randomize_progress = bool(randomize_progress)

        # Validate function or code
        if self.func is None and self.function_code is None:
            raise ValueError("Tool requires either a function or function_code")
        if self.function_code is not None:
            _validate_function_code_has_no_reserved_params(self.name, self.function_code)

        # Initialize secure executor if needed
        if self.secure_execution and self.function_code:
            self._secure_executor = SecureExecutor(timeout=self.execution_timeout, mode=self.sandbox_mode)

        # Analyze function if provided
        if self.func:
            self._is_async = inspect.iscoroutinefunction(self.func)
        else:
            self._is_async = False

        # Cache signature/param info once to avoid repeated inspect.signature calls.
        self._has_params = False
        self._param_names: list[str] = []
        self._has_public_params = False
        self._accepts_var_kwargs = False
        if self.func:
            try:
                sig = inspect.signature(self.func)
                self._accepts_var_kwargs = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
                params = [
                    p
                    for p in sig.parameters.values()
                    if p.name not in ("self", "cls") and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
                ]
                self._param_names = [p.name for p in params]
                self._has_public_params = any(p.name not in FRAMEWORK_INJECTED_PARAM_NAMES for p in params)
                self._has_params = len(self._param_names) > 0
            except (TypeError, ValueError):
                # Treat unknown signature as "has params" so we don't silently skip validation.
                self._has_params = True
                self._has_public_params = True
            for param_name in self._param_names:
                if param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
                    raise _reserved_param_error(self.name, param_name)

        # Use provided schema or generate from function signature
        if provided_schema is not None:
            if isinstance(provided_schema, dict):
                # UI-created tools may provide an OpenAI/JSON-schema-like args dict.
                # Convert it to a Pydantic model so validation is consistently enforced.
                _validate_schema_has_no_reserved_params(self.name, provided_schema)
                public_schema = _strip_framework_injected_params_from_schema(provided_schema)
                converted = create_model_from_openai_schema(public_schema, model_name=f"{name}ParametersFromSchema")
                self.args_schema = converted
            else:
                _validate_model_has_no_reserved_params(self.name, provided_schema)
                self.args_schema = provided_schema
        else:
            # Generate schema from function signature
            self.args_schema = self._generate_schema()

        # Infer content type from return type annotation
        self.inferred_content_type = self._infer_content_type()

        # Setup retry configuration
        self._retry_config = self._setup_retry_config()

    def _invalidate_openai_schema_cache(self) -> None:
        cache = cast(dict[str, Any], self.__dict__)
        for attr in ("_openai_parameters_schema", "_tool_definition", "input_schema_openai", "parameter_type_hints"):
            cache.pop(attr, None)

    def configure_execution_policy(self, *, auth: str | None, supports_async: bool) -> None:
        tool_auth = validate_tool_execution_policy(
            tool_name=self.name,
            auth=auth,
            supports_async=supports_async,
        )
        changed = self.auth != tool_auth or self.supports_async != supports_async
        self.auth = tool_auth
        self.supports_async = supports_async
        if changed:
            self._invalidate_openai_schema_cache()

    def configure_runtime_visibility(self, runtime_visibility: str | None) -> None:
        visibility = runtime_visibility or TOOL_RUNTIME_VISIBILITY_ALWAYS
        if visibility not in TOOL_RUNTIME_VISIBILITY_VALUES:
            raise ValueError(
                f"Tool {self.name!r} runtime_visibility must be one of {sorted(TOOL_RUNTIME_VISIBILITY_VALUES)}"
            )
        self.runtime_visibility = cast(ToolRuntimeVisibility, visibility)

    def refresh_function_contract(
        self,
        *,
        func: Callable,
        description: str,
        param_descriptions: dict[str, str],
    ) -> None:
        """Refresh hot-reloaded function metadata and public schema."""
        self.func = func
        self.description = description
        self.param_descriptions = dict(param_descriptions)
        self._is_async = inspect.iscoroutinefunction(self.func)
        self._has_params = False
        self._param_names = []
        self._has_public_params = False
        self._accepts_var_kwargs = False
        try:
            sig = inspect.signature(self.func)
            self._accepts_var_kwargs = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
            params = [
                p
                for p in sig.parameters.values()
                if p.name not in ("self", "cls") and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
            ]
            self._param_names = [p.name for p in params]
            self._has_public_params = any(p.name not in FRAMEWORK_INJECTED_PARAM_NAMES for p in params)
            self._has_params = len(self._param_names) > 0
        except (TypeError, ValueError):
            self._has_params = True
            self._has_public_params = True
        for param_name in self._param_names:
            if param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
                raise _reserved_param_error(self.name, param_name)
        self.args_schema = self._generate_schema()
        self.inferred_content_type = self._infer_content_type()
        self._invalidate_openai_schema_cache()

    def _generate_schema(self) -> type | None:
        """Generate parameter schema from function signature."""
        if not self.func:
            return None

        try:
            return create_model_from_signature(
                func=self.func,
                func_name=self.func.__name__,
                param_descriptions=self.param_descriptions,
                exclude_parameters=FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES,
            )
        except (ValueError, TypeError, RuntimeError) as e:
            raise ValueError(f"Failed to generate schema for tool '{self.name}': {e}") from e

    def _setup_retry_config(self) -> dict[str, Any]:
        """Setup retry configuration using RetryManager."""
        # Handle None case for retry_on_exceptions
        retry_exceptions = self.retry_on_exceptions if self.retry_on_exceptions is not None else []

        return RetryManager.configure_retry(
            strategy=self.retry_strategy,
            max_retries=self.max_retries,
            retry_delay=self.retry_delay,
            backoff_factor=self.backoff_factor,
            retry_on_exceptions=retry_exceptions,
            max_retry_time=self.max_retry_time,
        )

    def _infer_content_type(self) -> str | None:
        """Infer content type from function return type annotation."""
        if not self.func:
            return None

        try:
            type_hints = get_type_hints(self.func)
            return_type = type_hints.get("return")

            if not return_type:
                return None

            # Extract type name from the annotation
            if hasattr(return_type, "__name__"):
                return return_type.__name__  # e.g., "dict", "str", "SearchWebResult"
            elif hasattr(return_type, "_name"):
                return return_type._name  # e.g., "List", "Dict" for generic types
            else:
                # Fallback for complex types
                type_str = str(return_type)
                # Extract the main type name for complex types like "List[Dict[str, Any]]"
                if hasattr(return_type, "__origin__"):
                    origin = getattr(return_type, "__origin__", None)
                    if origin is not None and hasattr(origin, "__name__"):
                        return origin.__name__
                return type_str

        except (ValueError, TypeError, RuntimeError) as e:
            logger.debug(f"Failed to infer content type for tool '{self.name}': {e}")
            return None

    def validate_parameters(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        Validate tool parameters using AISuite-style clean validation.

        Args:
            args: Dictionary of arguments to validate

        Returns:
            Dict of validated and parsed arguments

        Raises:
            ToolValidationError: If validation fails with LLM-friendly error message
        """
        if not self.args_schema:
            raise ToolValidationError(
                message=f"Tool '{self.name}' cannot validate parameters because it has no schema.",
                tool_name=self.name,
                details={"provided_args": redact_value(args)},
            )

        try:
            return validate_parameters_clean(args=args, param_model=self.args_schema, tool_name=self.name)

        except Exception as validation_error:
            logger.error(
                f"Parameter validation failed for tool '{self.name}'",
                extra={
                    "tool_name": self.name,
                    "provided_args": redact_value(args),
                    "error_type": type(validation_error).__name__,
                    "error_message": redact_text(str(validation_error)),
                },
            )

            # Wrap in ToolValidationError if not already a ToolError
            if isinstance(validation_error, ToolError):
                raise validation_error

            enhanced_error = ToolValidationError(
                message=str(validation_error),
                tool_name=self.name,
                details={"inputs": redact_value(args)},
                execution_id=f"validate_{self.name}",
            )
            enhanced_error.__cause__ = validation_error

            raise enhanced_error from validation_error

    def get_parameter_info(self) -> dict[str, Any]:
        """
        Get detailed information about tool parameters for debugging.

        Returns:
            Dictionary with parameter information including types, defaults, and requirements
        """
        if not self.args_schema:
            return {"error": "No schema available"}

        param_info = {}
        for name, field in self.args_schema.model_fields.items():
            param_info[name] = {
                "type": (str(field.annotation) if hasattr(field, "annotation") else "unknown"),
                "required": field.is_required(),
                "default": field.default if not field.is_required() else None,
                "description": field.description or "",
            }

        return {
            "tool_name": self.name,
            "function_name": self.func.__name__ if self.func else "unknown",
            "parameters": param_info,
            "total_params": len(param_info),
            "required_params": sum(1 for info in param_info.values() if info["required"]),
            "retry_config": {
                "strategy": (self.retry_strategy.value if self.retry_strategy else "none"),
                "max_retries": self.max_retries,
                "retry_enabled": self._retry_config["retry_enabled"],
            },
            "security": {
                "secure_execution": self.secure_execution,
                "has_function_code": self.function_code is not None,
                "execution_timeout": self.execution_timeout,
                "auth": self.auth,
                "supports_async": self.supports_async,
            },
        }

    @cached_property
    def parameter_type_hints(self) -> dict[str, str]:
        """Path-keyed, display-oriented labels for public parameter annotations."""
        return build_parameter_type_hints(self.args_schema)

    @cached_property
    def _openai_parameters_schema(self) -> dict[str, Any]:
        """Single source of truth for OpenAI parameter schema (cached)."""
        if not self.args_schema:
            base_schema: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        else:
            try:
                base_schema = get_parameter_schema_clean(self.args_schema)
            except (ValueError, TypeError, RuntimeError) as e:
                # MalformedSchemaError (FrameworkError) propagates — a tool
                # with a broken schema must fail loudly rather than expose
                # an empty-properties shape that lets the LLM emit anything.
                raise ValueError(f"Failed to generate schema for tool '{self.name}': {e}") from e
        properties = base_schema.setdefault("properties", {})
        if isinstance(properties, dict):
            if self.supports_async:
                properties.setdefault(
                    "blocking",
                    {
                        "type": "boolean",
                        "description": (
                            "Whether to wait for this tool result in the current turn. Set false to run in background."
                        ),
                        "default": True,
                    },
                )
            else:
                properties.pop("blocking", None)
        required = base_schema.get("required")
        if isinstance(required, list):
            base_schema["required"] = [r for r in required if r != "blocking"]
        return base_schema

    @cached_property
    def _tool_definition(self) -> dict[str, Any]:
        """Cached OpenAI function calling format. Built once since name/description/schema are immutable."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self._openai_parameters_schema,
            },
        }

    def get_tool_definition(self) -> dict[str, Any]:
        """Return the cached OpenAI function-calling definition.

        The definition is built once from immutable inputs (name, description,
        parameter schema) and is read-only for every consumer: the LLM request
        path passes it through unchanged and the identity-keyed caches in
        ``litellm_service`` rely on stable object identity. The only mutating
        consumer, ``ToolManager._tool_definition_for_cache``, rebuilds a fresh
        container before rewriting the model-facing name.
        """
        return self._tool_definition

    @cached_property
    def input_schema_openai(self) -> dict[str, Any]:
        """Get OpenAI parameters schema for compatibility."""
        return self._openai_parameters_schema

    def register_with_agent(self, agent) -> None:
        """Register this tool with an agent."""
        if hasattr(agent, "register_tool"):
            agent.register_tool(self)
        elif hasattr(agent, "register_executable"):
            agent.register_executable(self)
        else:
            raise ValueError("Agent does not support tool registration")

    async def run(
        self,
        input: str | dict[str, Any],
        stream: bool = True,
        verbose: bool = False,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        **kwargs,
    ) -> AsyncGenerator[Event, None]:
        """
        Execute tool with enhanced metadata including content_type and icon_color.

        Overrides the base Executable.run() method to provide enhanced metadata
        that includes inferred content_type and explicit icon_color.
        """
        request_context = kwargs.get("request_context")
        bind_resource_scopes_from_request_context(request_context)
        bind_tool_approval_policies_from_request_context(request_context)

        # Create enhanced metadata if not provided
        if metadata is None:
            additional: dict[str, Any] = {}
            override = kwargs.get("approval_config_override", _UNSET)
            effective_config = self._effective_approval_config(override)
            needs_approval = bool(effective_config and effective_config.enabled)
            if needs_approval:
                additional["require_approval"] = True
            metadata = EventMetadata(
                icon=self.icon,
                display_name=self.label or self.name,
                description=self.description,
                content_type=self.inferred_content_type,
                icon_color=self.icon_color,
                animation_type=self.animation_type,
                show_prompt_to_user=self.show_prompt_to_user,
                show_in_timeline=self.show_in_timeline,
                show_in_panel=self.show_in_panel,
                source_type=self.source_type,
                additional_data=additional,
            )

        # Ensure request-scoped user identity is available to tools that rely on
        # hidden framework kwargs (for example ask_question ownership binding).
        if kwargs.get("user_id") is None:
            context_user_id = get_user_id()
            if context_user_id:
                kwargs["user_id"] = context_user_id

        # Call the parent run method with enhanced metadata
        async for event in super().run(
            input=cast(str, input),
            stream=stream,
            verbose=verbose,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=metadata,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            **kwargs,
        ):
            yield event

    def register_with_agents(self, agents: list) -> None:
        """Register this tool with multiple agents."""
        for agent in agents:
            self.register_with_agent(agent)

    @property
    def id(self) -> str:
        """Get the unique identifier for this tool."""
        return self._id

    @property
    def role(self) -> ExecutionType:
        """Execution role for this callable. ``Tool`` instances are always TOOL."""
        return ExecutionType.TOOL

    async def _execute_with_retry(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any] | None = None,
        execution_timeout_override: float | None | _Sentinel = _UNSET,
    ) -> Any:
        """Execute the function with retry logic and security."""

        async def execute_function():
            await self._initialize_client_dependencies()
            # Use secure execution if configured and function code is available
            if self.secure_execution and self.function_code and self._secure_executor:
                return await self._execute_securely(
                    validated_args,
                    context,
                    execution_timeout=self._effective_execution_timeout(execution_timeout_override),
                )
            elif self.func:
                return await self._execute_function_directly(
                    validated_args,
                    context,
                    runtime_kwargs=runtime_kwargs,
                )
            else:
                raise ValueError("No function or function code available for execution")

        async def execute_with_timeout():
            try:
                # Use the unified executable-level timeout budget (default 300s).
                return await await_with_cancellation(
                    execute_function(),
                    cancellation_token=context.cancellation_token,
                    call_id=context.call_id,
                    timeout=float(self.timeout),
                )
            except asyncio.TimeoutError as e:
                raise ToolExecutionError(
                    message=f"Tool execution timed out after {self.timeout} seconds",
                    tool_name=self.name,
                    inputs=redact_value(validated_args),
                    execution_id=f"execute_{self.name}",
                    is_retryable=False,
                    error_type="TIMEOUT",
                    details={"timeout_seconds": self.timeout},
                ) from e

        # Execute with retry if enabled
        if self._retry_config["retry_enabled"]:
            try:
                return await RetryManager.execute_with_retry(execute_with_timeout, self._retry_config)
            except (asyncio.CancelledError, OperationCancelled):
                raise
            except Exception as e:
                # Create or enhance the error
                if not isinstance(e, ToolExecutionError):
                    error_type = "TIMEOUT" if isinstance(e, asyncio.TimeoutError) else None
                    execution_error = ToolExecutionError(
                        message=redact_text(str(e)),
                        tool_name=self.name,
                        inputs=redact_value(validated_args),
                        execution_id=f"execute_{self.name}",
                        is_retryable=False,
                        error_type=error_type,
                    )
                    execution_error.__cause__ = e
                else:
                    execution_error = e

                logger.error(
                    f"Tool '{self.name}' failed after retries",
                    extra={
                        "tool_name": self.name,
                        "function_name": self.func.__name__ if self.func else "unknown",
                        "retry_attempts": self._retry_config.get("max_attempts", 1) - 1,
                        "retry_strategy": (self.retry_strategy.value if self.retry_strategy else "none"),
                        "error_type": type(e).__name__,
                        "error_message": redact_text(str(e)),
                        "secure_execution": self.secure_execution,
                    },
                )

                raise execution_error from e
        else:
            try:
                return await execute_with_timeout()
            except OperationCancelled:
                raise
            except asyncio.CancelledError:
                raise
            except ToolError:
                raise
            except Exception as e:
                error_type = "TIMEOUT" if isinstance(e, asyncio.TimeoutError) else "EXECUTION_ERROR"
                execution_error = ToolExecutionError(
                    message=redact_text(str(e)),
                    tool_name=self.name,
                    inputs=redact_value(validated_args),
                    execution_id=f"execute_{self.name}",
                    is_retryable=False,
                    error_type=error_type,
                )
                execution_error.__cause__ = e
                raise execution_error from e

    def _effective_execution_timeout(self, execution_timeout_override: float | None | _Sentinel = _UNSET) -> float:
        if isinstance(execution_timeout_override, _Sentinel) or execution_timeout_override is None:
            return float(self.execution_timeout)
        if (
            isinstance(execution_timeout_override, bool)
            or not isinstance(execution_timeout_override, int | float)
            or execution_timeout_override <= 0
        ):
            raise ToolExecutionError(
                message="execution_timeout_override must be a positive number",
                tool_name=self.name,
                inputs={},
                execution_id=f"execute_{self.name}",
                is_retryable=False,
                error_type="CONFIGURATION_ERROR",
            )
        return float(execution_timeout_override)

    async def _execute_securely(
        self,
        validated_args: dict[str, Any],
        _context: ExecutionContext,
        execution_timeout: float | None = None,
    ) -> Any:
        """Execute function code securely in sandbox."""
        if not self.function_code:
            raise ValueError("No function code available for secure execution")

        if not self._secure_executor:
            raise ValueError("No secure executor available for secure execution")
        effective_timeout = float(execution_timeout if execution_timeout is not None else self.execution_timeout)

        # Extract function name from code
        function_name = self._extract_function_name(self.function_code)

        # Convert args to tuple and kwargs
        args = ()
        kwargs = dict(validated_args)
        accepts_credentials, accepts_var_kwargs = self._function_code_accepts_hidden_kwarg(
            self.function_code,
            function_name,
            "credentials",
        )
        if accepts_credentials or (self.credentials is not None and accepts_var_kwargs):
            kwargs["credentials"] = self._credentials_for_injection()

        outer_start = time.monotonic()

        def execute_sync():
            # Type assertion - we've already checked these are not None above
            assert self._secure_executor is not None
            assert self.function_code is not None
            return self._secure_executor.execute_securely(self.function_code, function_name, args, kwargs)

        # Execute in thread pool with proper cleanup
        try:
            result = await run_with_timeout(
                execute_sync,
                timeout=effective_timeout,
                timeout_type="general",
                wrap_errors=False,
                _executor=get_sandbox_tool_executor(),
            )

            if not result.success:
                self._observe_custom_secure_tool_execution(
                    success=False,
                    duration_seconds=result.execution_time or (time.monotonic() - outer_start),
                    error_type="SECURE_EXECUTION_ERROR",
                    error_message=result.error,
                )
                raise ToolExecutionError(
                    message=f"Secure execution failed: {redact_text(str(result.error))}",
                    tool_name=self.name,
                    inputs=redact_value(validated_args),
                    execution_id=f"secure_execute_{self.name}",
                    is_retryable=False,
                    error_type="SECURE_EXECUTION_ERROR",
                )

            logger.debug(f"Tool '{self.name}' executed securely in {result.execution_time:.3f}s")
            self._observe_custom_secure_tool_execution(
                success=True,
                duration_seconds=result.execution_time or (time.monotonic() - outer_start),
            )
            return result.result

        except asyncio.TimeoutError as e:
            self._observe_custom_secure_tool_execution(
                success=False,
                duration_seconds=time.monotonic() - outer_start,
                error_type="TIMEOUT",
                error_message=str(e),
            )
            raise ToolExecutionError(
                message=f"Tool execution timed out after {effective_timeout} seconds",
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=f"secure_execute_{self.name}",
                is_retryable=False,
                error_type="TIMEOUT",
                details={"timeout_seconds": effective_timeout},
            ) from e
        except asyncio.CancelledError:
            raise
        except ToolExecutionError:
            raise
        except Exception as e:
            self._observe_custom_secure_tool_execution(
                success=False,
                duration_seconds=time.monotonic() - outer_start,
                error_type=type(e).__name__,
                error_message=str(e),
            )
            raise

    def _is_custom_secure_tool(self) -> bool:
        metadata = self.persistent_metadata or {}
        return (
            self.persistent_tool_type in {"custom", "customer_toolkit"}
            or metadata.get("origin") in {"custom", "customer_toolkit"}
            or metadata.get("created_via") == "api"
        )

    def _observe_custom_secure_tool_execution(
        self,
        *,
        success: bool,
        duration_seconds: float,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """Emit redacted telemetry for tenant-owned sandboxed tools."""
        if not self._is_custom_secure_tool():
            return

        metadata = self.persistent_metadata or {}
        origin = str(metadata.get("origin") or self.persistent_tool_type or "custom")
        data = {
            "tenant": get_current_tenant(),
            "tool_name": self.name,
            "tool_type": self.persistent_tool_type,
            "origin": origin,
            "toolkit_id": metadata.get("toolkit_id"),
            "toolkit_version": metadata.get("toolkit_version"),
            "sandbox_mode": self.sandbox_mode,
            "success": success,
            "duration_seconds": duration_seconds,
            "timeout_seconds": self.execution_timeout,
            "error_type": error_type,
            "error_message": redact_text(error_message or "") if error_message else None,
        }
        logger.info(
            "Custom secure tool execution completed" if success else "Custom secure tool execution failed",
            event="custom_tool.execution",
            data=data,
        )

        try:
            from framework.observability.metrics import MetricsClient

            tags = [
                f"origin:{origin}",
                f"tool_type:{self.persistent_tool_type or 'unknown'}",
                f"sandbox_mode:{self.sandbox_mode}",
                f"success:{str(success).lower()}",
                f"error_type:{error_type or 'none'}",
            ]
            metrics = MetricsClient.get()
            metrics.histogram("custom_tool.execution.duration_seconds", duration_seconds, tags=tags)
            metrics.increment("custom_tool.execution.count", tags=tags)
            if not success:
                metrics.increment("custom_tool.execution.errors", tags=tags)
        except Exception:  # noqa: BLE001 - telemetry must never break tool execution
            pass

    async def _execute_function_directly(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any] | None = None,
    ) -> Any:
        """Execute function directly (non-secure)."""
        func = self.func
        if func is None:
            raise ValueError("No function available for direct execution")

        runtime_kwargs = runtime_kwargs or {}

        # Framework-injected context for tools that opt into hidden kwargs.
        # cancellation_token is included so tools that dispatch their
        # own sub-agents (e.g. model_council → ModelCouncilAgent via execute_as_tool)
        # can thread the parent's cancel signal into the child — otherwise
        # a root cancel never reaches the nested sub-agent because
        # execute_as_tool registers a fresh token under the child's call_id.
        framework_kwargs: dict[str, Any] = {
            "conversation_id": context.conversation_id,
            "message_id": context.message_id,
            "conversation_history": context.conversation_history,
            "call_id": context.call_id,
            "parent_call_id": context.parent_call_id,
            "root_call_id": context.root_call_id,
            "user_id": context.user_id,
            "verbose": context.verbose,
            "cancellation_token": context.cancellation_token,
        }
        if self.credentials is not None or "credentials" in self._param_names:
            framework_kwargs["credentials"] = self._credentials_for_injection()

        if self._accepts_var_kwargs:
            validated_args = {
                **runtime_kwargs,
                **framework_kwargs,
                **validated_args,
            }
        else:
            for key, value in {**runtime_kwargs, **framework_kwargs}.items():
                if key in self._param_names and key not in validated_args:
                    validated_args[key] = value

        # Execute function (empty validated_args is harmless for **-unpacking)
        if self._is_async:
            return await func(**validated_args) if self._has_params else await func()

        def _call_sync_tool() -> Any:
            return func(**validated_args) if self._has_params else func()

        # Intentional: blocking sync tools must not pin the event loop, or
        # cancellation/SSE heartbeats cannot complete until the function returns.
        # Dispatched on the dedicated, app-owned tool threadpool — NOT the
        # asyncio default executor, which is shared with run_with_timeout and
        # every other run_in_executor(None, …); a burst of blocking sync tools
        # there would starve all other loop-offloaded work process-wide.
        # contextvars.copy_context().run mirrors asyncio.to_thread exactly so
        # request ContextVars (tenant, etc.) are still readable in the worker;
        # tools return state explicitly rather than mutating ContextVars.
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        return await loop.run_in_executor(get_tool_executor(), ctx.run, _call_sync_tool)

    def _extract_function_name(self, code: str) -> str:
        """Extract function name from code."""
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    return node.name
            raise ValueError("No function definition found in code")
        except Exception as e:
            raise ValueError(f"Failed to extract function name: {e}") from e

    def _credentials_for_injection(self) -> dict[str, Any]:
        """Return a defensive copy of stored credentials for hidden kwarg injection."""
        return copy.deepcopy(self.credentials) if isinstance(self.credentials, dict) else {}

    async def _initialize_client_dependencies(self) -> None:
        """Best-effort pre-initialization for declared client singletons."""
        for client_name in self.client_dependencies:
            try:
                await get_client(client_name)
            except ValueError:
                logger.debug(
                    f"Tool '{self.name}' declares client dependency '{client_name}', "
                    "but no singleton is registered in this process"
                )
            except (RuntimeError, OSError, TypeError) as e:
                logger.warning(
                    f"Failed to initialize client dependency '{client_name}' "
                    f"for tool '{self.name}': {redact_text(str(e))}"
                )

    def _function_code_accepts_hidden_kwarg(self, code: str, function_name: str, param_name: str) -> tuple[bool, bool]:
        """Return (explicit_param, **kwargs) for a top-level function in code."""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False, False
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name != function_name:
                continue
            explicit_params = [*node.args.args, *node.args.kwonlyargs]
            accepts_param = any(arg.arg == param_name for arg in explicit_params)
            accepts_var_kwargs = node.args.kwarg is not None
            return accepts_param, accepts_var_kwargs
        return False, False

    def requires_approval(self) -> bool:
        """Check if this tool requires approval."""
        return self.approval_config is not None and self.approval_config.enabled

    def _parse_and_validate_input(self, input: str | dict[str, Any]) -> dict[str, Any]:
        """Parse input and validate against schema."""
        args = dict(
            parse_tool_input_to_args(
                tool_name=self.name,
                raw_input=input,
            )
        )
        for param_name in FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES:
            args.pop(param_name, None)

        if self.args_schema is not None:
            validated_args = self.validate_parameters(args)
            logger.debug(f"Tool '{self.name}' parameters validated successfully")
            return validated_args

        if self._has_public_params:
            return self.validate_parameters(args)

        if self.func and self._has_params:
            return {}

        return args

    async def _await_approval_response(
        self,
        future: asyncio.Future,
        context: ExecutionContext,
    ) -> Any:
        """Wait for approval without cancelling the manager-owned future."""
        cancellation_token = context.cancellation_token
        if cancellation_token is None:
            return await future
        if cancellation_token.is_set():
            raise OperationCancelled(context.call_id)

        cancel_task = asyncio.create_task(cancellation_token.wait())
        try:
            done, _ = await asyncio.wait({future, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            if future in done:
                return future.result()
            raise OperationCancelled(context.call_id)
        finally:
            cancel_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_task

    async def _wait_for_approval_escalation(self, mgr: Any, request_id: str, future: asyncio.Future) -> bool:
        """Return once a pending approval has actually been re-armed as escalated."""
        while not future.done():
            try:
                request = await mgr.get_approval_request(request_id)
            except Exception as exc:  # noqa: BLE001 - escalation visibility must not break approval waiting
                logger.warning(f"Failed checking approval escalation state for {request_id}: {exc}")
                return False
            if request is not None and getattr(request, "escalated", False):
                return True
            await asyncio.sleep(0.1)
        return False

    def _approval_escalated_event(
        self,
        *,
        approval_request: ApprovalRequest,
        context: ExecutionContext,
        timeout: int,
    ) -> Event:
        return Event(
            type=EventType.APPROVAL_ESCALATED,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={
                "id": approval_request.id,
                "tool_name": self.name,
                "timeout": timeout,
            },
            metadata=EventMetadata(
                icon=self.icon or getattr(self, "_default_icon", None),
                display_name=self.label or self.name,
                description="Approval escalated",
                content_type="approval",
                show_prompt_to_user=self.show_prompt_to_user,
                show_in_timeline=self.show_in_timeline,
            ),
            seq=context.next_seq(),
        )

    @staticmethod
    def _coerce_approval_status(status: Any) -> ApprovalStatus | None:
        if isinstance(status, ApprovalStatus):
            return status
        try:
            return ApprovalStatus(str(status))
        except (TypeError, ValueError):
            return None

    def _effective_approval_config(
        self,
        approval_config_override: "ApprovalConfig | None | _Sentinel" = _UNSET,
    ) -> ApprovalConfig | None:
        effective_config: ApprovalConfig | None = (
            self.approval_config if isinstance(approval_config_override, _Sentinel) else approval_config_override
        )
        return apply_tool_approval_policy(self.name, effective_config)

    async def _handle_approval_workflow(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        approval_config_override: "ApprovalConfig | None | _Sentinel" = _UNSET,
    ) -> AsyncIterator[Event]:
        """Handle approval request/response cycle if configured.

        Args:
            approval_config_override: Per-agent approval config from the
                agent_tools junction table. When provided (including None),
                it takes priority over self.approval_config.
        """
        effective_config = self._effective_approval_config(approval_config_override)
        if not (effective_config and effective_config.enabled):
            return

        mgr = get_approval_manager()
        timeout = int(getattr(effective_config, "timeout_seconds", 300))

        # Create and register the approval request with the manager (streaming-friendly)
        approval_request = ApprovalRequest(
            tool_id=self.id,
            tool_name=self.name,
            arguments=validated_args,
            description=self.description,
            conversation_id=context.conversation_id,
            user_id=getattr(context, "user_id", None) or get_user_id(),
            agent_name=getattr(context, "agent_name", None) or get_agent_name(),
            call_id=context.call_id,
            session_id=getattr(context, "session_id", None),
            timeout_seconds=timeout,
        )

        future = await mgr.register_pending_request(
            approval_request,
            effective_config,
        )

        # Emit approval_required with the actual request id
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={
                "id": approval_request.id,
                "tool_id": getattr(self, "id", None),
                "tool_name": self.name,
                # Snapshot the args at the moment the approval was requested.
                # If reviewers modify them, the post-approval branch below
                # mutates `validated_args` in place via `clear()` + `update()`;
                # any consumer that retained this Event would otherwise see
                # the modified values instead of what was actually presented.
                "arguments": dict(validated_args),
                "timeout": timeout,
                "conversation_id": context.conversation_id,
                "call_id": context.call_id,
            },
            metadata=EventMetadata(
                icon=self.icon or getattr(self, "_default_icon", None),
                display_name=self.label or self.name,
                description="Waiting for approval…",
                content_type="approval",
                icon_color=self.icon_color,
                animation_type=self.animation_type,
                show_prompt_to_user=self.show_prompt_to_user,
                show_in_timeline=self.show_in_timeline,
                show_in_panel=self.show_in_panel,
                source_type=self.source_type,
            ),
            seq=context.next_seq(),
        )

        escalation_emitted = False
        escalation_task: asyncio.Task[bool] | None = None
        if effective_config.escalate_on_timeout:
            escalation_task = asyncio.create_task(self._wait_for_approval_escalation(mgr, approval_request.id, future))
        try:
            response_task = asyncio.create_task(self._await_approval_response(future, context))
            wait_tasks: set[asyncio.Task[Any]] = {response_task}
            if escalation_task is not None:
                wait_tasks.add(escalation_task)

            response = None
            while response is None:
                done, _pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
                if escalation_task is not None and escalation_task in done:
                    wait_tasks.discard(escalation_task)
                    if escalation_task.result():
                        escalation_emitted = True
                        yield self._approval_escalated_event(
                            approval_request=approval_request,
                            context=context,
                            timeout=timeout,
                        )
                    escalation_task = None
                if response_task in done:
                    response = response_task.result()
        except (OperationCancelled, asyncio.CancelledError, GeneratorExit):
            with contextlib.suppress(Exception):
                await mgr.cancel_approval(
                    approval_request.id,
                    reason="Execution was cancelled while waiting for approval",
                    canceller_id=approval_request.user_id or "system",
                )
            raise
        finally:
            if escalation_task is not None:
                escalation_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await escalation_task
            cleanup_request = getattr(mgr, "_cleanup_request", None)
            if callable(cleanup_request):
                cleanup = cast(Callable[[str], Awaitable[None]], cleanup_request)
                with contextlib.suppress(Exception):
                    await cleanup(approval_request.id)

        response_status = self._coerce_approval_status(getattr(response, "status", None))

        if response_status == ApprovalStatus.DENIED:
            denial_reason = getattr(response, "reason", None)
            approver = getattr(response, "approver", "Unknown")
            with contextlib.suppress(Exception):
                yield Event(
                    type=EventType.APPROVAL_DENIED,
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content={
                        "id": approval_request.id,
                        "tool_name": self.name,
                        "approver": approver,
                        "reason": denial_reason,
                    },
                    metadata=EventMetadata(
                        icon=self.icon or getattr(self, "_default_icon", None),
                        display_name=self.label or self.name,
                        description="Approval denied",
                        content_type="approval",
                        show_prompt_to_user=self.show_prompt_to_user,
                        show_in_timeline=self.show_in_timeline,
                    ),
                    seq=context.next_seq(),
                )
            message = f"Approval denied for tool '{self.name}' by {approver}"
            if denial_reason:
                message = f"{message}: {denial_reason}"
            raise ToolExecutionError(
                message=redact_text(message),
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="APPROVAL_DENIED",
                details={
                    "approval_request_id": approval_request.id,
                    "approver": approver,
                    "reason": denial_reason,
                },
            )
        elif response_status == ApprovalStatus.TIMEOUT:
            if getattr(response, "escalated", False) and not escalation_emitted:
                with contextlib.suppress(Exception):
                    yield self._approval_escalated_event(
                        approval_request=approval_request,
                        context=context,
                        timeout=timeout,
                    )
            with contextlib.suppress(Exception):
                yield Event(
                    type=EventType.APPROVAL_TIMEOUT,
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content={
                        "id": approval_request.id,
                        "tool_name": self.name,
                        "timeout": timeout,
                    },
                    metadata=EventMetadata(
                        icon=self.icon or getattr(self, "_default_icon", None),
                        display_name=self.label or self.name,
                        description="Approval timed out",
                        content_type="approval",
                        show_prompt_to_user=self.show_prompt_to_user,
                        show_in_timeline=self.show_in_timeline,
                    ),
                    seq=context.next_seq(),
                )
            raise ToolExecutionError(
                message=f"Approval request timed out for tool '{self.name}'",
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="APPROVAL_TIMEOUT",
                details={"approval_request_id": approval_request.id, "timeout_seconds": timeout},
            )
        elif response_status == ApprovalStatus.CANCELLED:
            reason = getattr(response, "reason", None) or "Approval request was cancelled"
            raise ToolExecutionError(
                message=redact_text(f"Approval cancelled for tool '{self.name}': {reason}"),
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="APPROVAL_CANCELLED",
                details={"approval_request_id": approval_request.id, "reason": reason},
            )
        elif response_status not in {ApprovalStatus.APPROVED, ApprovalStatus.BYPASSED}:
            status_label = getattr(response, "status", None)
            raise ToolExecutionError(
                message=redact_text(f"Approval did not resolve to an executable status for tool '{self.name}'"),
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="APPROVAL_INVALID_STATUS",
                details={"approval_request_id": approval_request.id, "status": str(status_label)},
            )
        else:
            modified_arguments = getattr(response, "modified_arguments", None)
            if modified_arguments is not None:
                updated_args = dict(modified_arguments)
                for param_name in FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES:
                    updated_args.pop(param_name, None)
                if self._has_public_params:
                    updated_args = self.validate_parameters(updated_args)
                elif self.func and self._has_params:
                    updated_args = {}
                validated_args.clear()
                validated_args.update(updated_args)

            # Approved / bypassed
            with contextlib.suppress(Exception):
                yield Event(
                    type=(
                        EventType.APPROVAL_BYPASSED
                        if response_status == ApprovalStatus.BYPASSED
                        else EventType.APPROVAL_APPROVED
                    ),
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content={
                        "id": approval_request.id,
                        "tool_name": self.name,
                        "approver": getattr(response, "approver", "System"),
                        "auto_approved": getattr(response, "auto_approved", False),
                        "modified_arguments": modified_arguments,
                    },
                    metadata=EventMetadata(
                        icon=self.icon or getattr(self, "_default_icon", None),
                        display_name=self.label or self.name,
                        description=(
                            "Approval bypassed" if response_status == ApprovalStatus.BYPASSED else "Approval granted"
                        ),
                        content_type="approval",
                        show_prompt_to_user=self.show_prompt_to_user,
                        show_in_timeline=self.show_in_timeline,
                    ),
                    seq=context.next_seq(),
                )

    async def _emit_result_events(
        self,
        result: Any,
        context: ExecutionContext,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[Event]:
        """Convert execution result to events."""
        # If the wrapped function returned an async generator/iterator, stream it.
        # ``AwaitableToolStream`` uses the generic async-iterator path so direct
        # callers can still ``await`` the tool and receive the final result.
        if _is_async_iterable_result(result):
            timeout_seconds = float(self.timeout) if timeout_seconds is None else max(0.0, float(timeout_seconds))
            deadline = time.monotonic() + timeout_seconds
            generator_exhausted = False
            interaction_timeout_pause_started_at: float | None = None
            emitted_result_delta = False
            terminal_result_from_events: Any | None = None
            saw_live_output = False
            result_iterator: AsyncIterator[Any] = result.__aiter__()
            try:
                while True:
                    try:
                        if interaction_timeout_pause_started_at is not None:
                            chunk = await result_iterator.__anext__()
                        else:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise asyncio.TimeoutError()
                            chunk = await asyncio.wait_for(result_iterator.__anext__(), timeout=remaining)
                    except StopAsyncIteration:
                        generator_exhausted = True
                        break

                    # If the chunk is already an Event, forward it directly
                    if isinstance(chunk, Event):
                        chunk_type = chunk.type
                        if not isinstance(chunk_type, EventType):
                            with contextlib.suppress(Exception):
                                chunk_type = EventType(chunk_type)
                        if isinstance(chunk_type, EventType) and chunk_type in USER_INTERACTION_EVENT_TYPES:
                            # User-interaction tools (for example ask_question) have their own
                            # request-level timeout semantics and should not be pre-empted by the
                            # generic tool async-generator timeout while waiting for user input.
                            if (
                                chunk_type in _INTERACTION_TIMEOUT_SUSPEND_START_EVENTS
                                and interaction_timeout_pause_started_at is None
                            ):
                                interaction_timeout_pause_started_at = time.monotonic()
                            elif (
                                chunk_type in _INTERACTION_TIMEOUT_SUSPEND_END_EVENTS
                                and interaction_timeout_pause_started_at is not None
                            ):
                                deadline += time.monotonic() - interaction_timeout_pause_started_at
                                interaction_timeout_pause_started_at = None

                        is_own_end_event = chunk_type == EventType.END and chunk.call_id == context.call_id
                        if is_own_end_event and isinstance(chunk.content, dict) and "result" in chunk.content:
                            terminal_result_from_events = chunk.content.get("result")
                        if is_own_end_event:
                            # The wrapped Executable owns the public lifecycle
                            # END. Treat generator END chunks as result signals
                            # so clients never see an END followed by more tool
                            # output and then another END from Executable.run().
                            continue

                        # Forward tool-emitted Event chunks as first-class events.
                        # Normalize sequencing and context linkage so downstream timeline
                        # consumers can order and render them consistently.
                        normalized_parent_call_id = (
                            chunk.parent_call_id if chunk.parent_call_id is not None else context.parent_call_id
                        )
                        normalized_metadata = chunk.metadata or context.metadata
                        live_content_type = get_live_stream_content_type(chunk.content)
                        if chunk_type == EventType.DELTA and live_content_type:
                            saw_live_output = True
                            normalized_metadata = (normalized_metadata or EventMetadata()).with_live_output(
                                live_content_type
                            )
                        normalized_seq = chunk.seq if chunk.seq is not None else context.next_seq()
                        normalized_event = replace(
                            chunk,
                            content=_bounded_tool_result_to_jsonable(chunk.content),
                            parent_call_id=normalized_parent_call_id,
                            root_call_id=context.root_call_id,
                            metadata=normalized_metadata,
                            seq=normalized_seq,
                        )
                        await self._persist_live_output_delta(normalized_event, context)
                        yield normalized_event
                        if (
                            chunk_type == EventType.DELTA
                            and chunk.call_id == context.call_id
                            and chunk.content is not None
                            and not live_content_type
                        ):
                            emitted_result_delta = True
                    else:
                        # Otherwise, wrap raw content in Event.delta
                        normalized_chunk = _bounded_tool_result_to_jsonable(chunk)
                        if normalized_chunk is None:
                            continue
                        live_content_type = get_live_stream_content_type(chunk) or get_live_stream_content_type(
                            normalized_chunk
                        )
                        if live_content_type:
                            saw_live_output = True
                        event_metadata = (
                            (context.metadata or EventMetadata()).with_live_output(live_content_type)
                            if live_content_type
                            else context.metadata
                        )
                        if not live_content_type:
                            emitted_result_delta = True
                        event = Event.delta(
                            call_id=context.call_id,
                            content=normalized_chunk,
                            parent_call_id=context.parent_call_id,
                            root_call_id=context.root_call_id,
                            metadata=event_metadata,
                            seq=context.next_seq(),
                        )
                        await self._persist_live_output_delta(event, context)
                        yield event

                if saw_live_output and not emitted_result_delta and terminal_result_from_events is None:
                    raise ToolExecutionError(
                        message=(
                            f"Tool '{self.name}' streamed live progress/result deltas but did not produce "
                            "a terminal result. Yield a final non-live value or Event.end(..., result=...)."
                        ),
                        tool_name=self.name,
                        inputs={},
                        execution_id=context.call_id,
                        is_retryable=False,
                        error_type="MISSING_TERMINAL_RESULT",
                    )

                if not emitted_result_delta and terminal_result_from_events is not None:
                    event = Event.delta(
                        call_id=context.call_id,
                        content=_bounded_tool_result_to_jsonable(terminal_result_from_events),
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=context.next_seq(),
                    )
                    await self._persist_live_output_delta(event, context)
                    yield event
            except asyncio.TimeoutError as e:
                raise ToolExecutionError(
                    message=f"Tool execution timed out after {timeout_seconds} seconds",
                    tool_name=self.name,
                    inputs={},
                    execution_id=f"execute_{self.name}",
                    is_retryable=False,
                    error_type="TIMEOUT",
                    details={"timeout_seconds": timeout_seconds},
                ) from e
            finally:
                if not generator_exhausted and isinstance(result_iterator, _AsyncCloseable):
                    with contextlib.suppress(Exception):
                        await result_iterator.aclose()
        else:
            # Single result - yield it as a single delta
            yield Event.delta(
                call_id=context.call_id,
                content=_bounded_tool_result_to_jsonable(result),
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

    async def _persist_live_output_delta(self, event: Event, context: ExecutionContext) -> None:
        if event.type != EventType.DELTA or event.call_id != context.call_id:
            return
        if not context.conversation_id or not context.call_id:
            return

        output_data = tool_result_to_jsonable(event.content)
        if not isinstance(output_data, dict):
            return
        live_content_type = get_live_stream_content_type(output_data)
        if not live_content_type:
            return

        await persist_live_stream_delta(
            output_data,
            content_type=live_content_type,
            call_id=context.call_id,
            conversation_id=context.conversation_id,
            tool_name=self.name,
        )

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """
        Execute the wrapped function using Executable protocol.

        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            **kwargs: Additional parameters

        Yields:
            Event.delta with progress updates and final result
        """
        # 1. Parse and validate input
        validated_args = self._parse_and_validate_input(input)

        # 2. Handle approval if required (per-agent override takes priority)
        approval_override = kwargs.pop("approval_config_override", _UNSET)
        execution_timeout_override = kwargs.pop("execution_timeout_override", _UNSET)
        async for event in self._handle_approval_workflow(
            validated_args, context, approval_config_override=approval_override
        ):
            yield event

        # 3. Drive the wrapped function alongside any declared progress rotation.
        # One emitter lifecycle wraps the entire result-consumption path:
        # awaiting ``_execute_with_retry`` (where coroutine tools do their work)
        # AND iterating ``_emit_result_events`` (where async-generator tools
        # actually run). Async-generator tools return the generator object
        # synchronously from ``_execute_with_retry`` and only do work when
        # consumed — so the emitter must stay alive through that consumption,
        # not stop the moment the retry coroutine returns.
        async for event in self._drive_with_progress_emission(
            validated_args,
            context,
            kwargs,
            execution_timeout_override=execution_timeout_override,
        ):
            yield event

    async def _drive_with_progress_emission(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any],
        execution_timeout_override: float | None | _Sentinel = _UNSET,
    ) -> AsyncIterator[Event]:
        """Run the wrapped function and emit declarative progress in parallel.

        Yields three kinds of events, interleaved:
        - ``ToolProgress`` deltas from the declarative rotation (when phrases declared)
        - ``Event``s emitted by the wrapped function (async-generator tools)
        - The terminal result delta(s)

        The emitter's lifecycle and the wrapped-work cleanup both live in a
        single ``finally:`` so external cancellation (consumer cancel,
        generator ``aclose()``) — which propagates as ``asyncio.CancelledError``
        (a ``BaseException``) past every typed ``except`` block — never leaks
        the background tasks the tool spawned.
        """
        emitter: DeclarativeProgressEmitter | None = None
        if self.progress_updates:
            emitter = DeclarativeProgressEmitter(
                self.progress_updates,
                interval_seconds=self.progress_update_interval_seconds,
                randomize=self.randomize_progress,
            )
            emitter.start()

        execution_started_at = time.monotonic()
        work_iter = self._tool_work_event_stream(
            validated_args,
            context,
            runtime_kwargs,
            execution_started_at,
            execution_timeout_override=execution_timeout_override,
        )
        next_work_task: asyncio.Task[Event] | None = asyncio.create_task(_next_event(work_iter))
        queue_task: asyncio.Task[ToolProgress] | None = None
        if emitter is not None:
            queue_task = asyncio.create_task(emitter.queue.get())
        try:
            while next_work_task is not None:
                if emitter is None:
                    # No declared progress — drive the work stream directly,
                    # without timer churn.
                    try:
                        event = await next_work_task
                    except StopAsyncIteration:
                        next_work_task = None
                        break
                    yield event
                    next_work_task = asyncio.create_task(_next_event(work_iter))
                    continue

                if queue_task is None:
                    queue_task = asyncio.create_task(emitter.queue.get())
                try:
                    done, _ = await asyncio.wait(
                        {next_work_task, queue_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except BaseException:
                    queue_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await queue_task
                    raise

                if queue_task is not None and queue_task in done:
                    payload = queue_task.result()
                    progress_event = progress_delta_event(payload, context)
                    await self._persist_live_output_delta(progress_event, context)
                    yield progress_event
                    queue_task = None

                if next_work_task in done:
                    try:
                        event = next_work_task.result()
                    except StopAsyncIteration:
                        next_work_task = None
                        # Drain any queued progress published just before the
                        # work finished so the final rotation reaches the user.
                        while not emitter.queue.empty():
                            payload = emitter.queue.get_nowait()
                            drain_event = progress_delta_event(payload, context)
                            await self._persist_live_output_delta(drain_event, context)
                            yield drain_event
                        break
                    yield event
                    next_work_task = asyncio.create_task(_next_event(work_iter))
        finally:
            if queue_task is not None and not queue_task.done():
                queue_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await queue_task
            if next_work_task is not None and not next_work_task.done():
                next_work_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await next_work_task
            with contextlib.suppress(Exception):
                await work_iter.aclose()
            if emitter is not None:
                await emitter.stop()

    async def _tool_work_event_stream(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any],
        execution_started_at: float,
        execution_timeout_override: float | None | _Sentinel = _UNSET,
    ) -> AsyncGenerator[Event, None]:
        """Drive ``_execute_with_retry`` then forward ``_emit_result_events`` output.

        Cleanup of the inner ``_execute_with_retry`` task lives in ``finally:``
        so external cancellation (``asyncio.CancelledError``, ``GeneratorExit``)
        never leaks the task — the retry coroutine and any sub-agent loops it
        spawned get cancelled along with this generator.
        """
        execute_task: asyncio.Task[Any] = asyncio.create_task(
            self._execute_with_retry(
                validated_args,
                context,
                runtime_kwargs=runtime_kwargs,
                execution_timeout_override=execution_timeout_override,
            )
        )
        try:
            result = await execute_task
            # Share a single timeout budget across execution + async-generator consumption.
            stream_timeout_seconds: float | None = None
            if _is_async_iterable_result(result):
                execution_elapsed = time.monotonic() - execution_started_at
                stream_timeout_seconds = max(0.0, float(self.timeout) - execution_elapsed)

            async for event in self._emit_result_events(
                result,
                context,
                timeout_seconds=stream_timeout_seconds,
            ):
                yield event
        finally:
            if not execute_task.done():
                execute_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await execute_task

    def to_dict(self) -> dict[str, Any]:
        """
        Convert tool to dictionary with metadata.

        Returns:
            Dictionary with tool information including parameters and configuration
        """
        base_dict = super().to_dict()

        return {
            **base_dict,
            "id": self.id,
            "label": self.label,
            "parameters": self._openai_parameters_schema,
            "group": self.group,
            "tags": self.tags,
            "secure_execution": self.secure_execution,
            "sandbox_mode": self.sandbox_mode,
            "execution_timeout": self.execution_timeout,
            "retry_strategy": self.retry_strategy,
            "max_retries": self.max_retries,
            "source_type": self.source_type,
            "show_prompt_to_user": self.show_prompt_to_user,
            "show_in_timeline": self.show_in_timeline,
            "show_in_panel": self.show_in_panel,
            "auth": self.auth,
            "supports_async": self.supports_async,
            "runtime_visibility": self.runtime_visibility,
            "client_dependencies": list(self.client_dependencies),
            "has_credentials": self.credentials is not None,
        }
