"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, OpenAI integration, and secure execution.
"""

import ast
import asyncio
import contextlib
import io
import inspect
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import math
import statistics
from typing import Any, Optional, get_type_hints

from wasm_exec import WasmExecutor

# Optional dependencies used by secure execution modes.
try:
    from RestrictedPython import compile_restricted
    from RestrictedPython.Eval import default_guarded_getitem
    from RestrictedPython.Guards import (
        guarded_iter_unpack_sequence,
        guarded_unpack_sequence,
        safe_builtins,
        safer_getattr,
    )
    from RestrictedPython.PrintCollector import PrintCollector
except ImportError:  # pragma: no cover
    compile_restricted = None  # type: ignore[assignment]
    default_guarded_getitem = None  # type: ignore[assignment]
    guarded_iter_unpack_sequence = None  # type: ignore[assignment]
    guarded_unpack_sequence = None  # type: ignore[assignment]
    safe_builtins = None  # type: ignore[assignment]
    safer_getattr = None  # type: ignore[assignment]
    PrintCollector = None  # type: ignore[assignment]

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import pandas as pd  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    pd = None  # type: ignore[assignment]

from framework.exceptions import (
    ToolError,
    ToolExecutionError,
    ToolValidationError,
    enhance_tool_error_for_llm,
)
from framework.llm.retry_manager import RetryManager
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalRequest,
    ApprovalStatus,
    RiskLevel,
)
from framework.models.enums import ExecutionType, RetryStrategy
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    Executable,
    ExecutionContext,
)
from framework.services.approval_manager import get_approval_manager
from framework.tools.clean_validation import (
    create_model_from_openai_schema,
    create_model_from_signature,
    get_parameter_schema_clean,
    parse_tool_input_to_args,
    validate_parameters_clean,
)
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


@dataclass
class SecureExecutionResult:
    """Result of secure code execution."""

    success: bool
    result: Any = None
    output: str = ""
    error: str | None = None
    execution_time: float = 0.0


class SecureExecutor:
    """Lightweight secure executor."""

    def __init__(self, timeout: float = 10.0, *, mode: str = "auto"):
        self.timeout = timeout
        self.mode = mode
        self._use_wasm = False
        self._executor = None
        self._initialize()

    def _initialize(self) -> None:
        """Initialize WASM executor with RestrictedPython fallback."""
        if self.mode == "restricted":
            # Force RestrictedPython path (when available).
            self._use_wasm = False
            self._executor = None
            return

        # Respect environment flag to disable WASM
        try:
            if str(os.getenv("AGENTFLOW_DISABLE_WASM", "false")).lower() in (
                "1",
                "true",
                "yes",
            ):
                logger.debug("WASM executor disabled via AGENTFLOW_DISABLE_WASM; using RestrictedPython")
                return
        except Exception:
            # If anything goes wrong reading env, proceed to try WASM
            pass
        # Try WASM first
        try:
            self._executor = WasmExecutor()
            self._use_wasm = True
            logger.info("WASM executor initialized successfully")
            return
        except ImportError:
            logger.debug("WASM executor not available, using RestrictedPython")
        except Exception as e:
            logger.debug(f"WASM executor failed: {e}, using RestrictedPython")
        finally:
            if self.mode == "wasm" and not self._use_wasm:
                raise RuntimeError("WASM execution mode requested but WASM executor is unavailable")

    def execute_securely(self, code: str, function_name: str, args: tuple, kwargs: dict) -> SecureExecutionResult:
        """Execute function call securely in sandbox."""
        if not self._use_wasm and not self._has_restricted_python():
            raise RuntimeError(
                "No secure execution environment available. "
                "WASM is disabled and RestrictedPython is not installed. "
                "Cannot execute code without sandboxing for security reasons."
            )

        start_time = time.time()

        try:
            # Prepare secure execution code
            execution_code = self._prepare_execution_code(code, function_name, args, kwargs)

            if self._use_wasm and self._executor:
                # Execute in WASM sandbox
                result = self._executor.exec(execution_code)
                execution_time = time.time() - start_time

                return SecureExecutionResult(
                    success=True,
                    result=self._parse_result(result),
                    output=str(result),
                    execution_time=execution_time,
                )
            else:
                # Execute with RestrictedPython
                return self._execute_with_restricted_python(execution_code, start_time)

        except Exception as e:
            execution_time = time.time() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"Secure execution failed: {str(e)}",
                execution_time=execution_time,
            )

    def _has_restricted_python(self) -> bool:
        """Check if RestrictedPython is available."""
        return compile_restricted is not None

    def _prepare_execution_code(self, code: str, function_name: str, args: tuple, kwargs: dict) -> str:
        """Prepare code for secure execution."""
        # Convert arguments to JSON-serializable format
        try:
            args_json = json.dumps(list(args))
            kwargs_json = json.dumps(kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Function arguments must be JSON-serializable: {e}")

        # Escape single quotes in JSON strings
        args_json = args_json.replace("'", "\\'")
        kwargs_json = kwargs_json.replace("'", "\\'")

        # Create execution code without triple quotes
        execution_code = code + "\n\n"
        execution_code += "# Execute function securely\n"
        execution_code += "import json\n"
        execution_code += f"args = json.loads('{args_json}')\n"
        execution_code += f"kwargs = json.loads('{kwargs_json}')\n"
        execution_code += f"result = {function_name}(*args, **kwargs)\n"
        execution_code += "print(json.dumps(result) if result is not None else 'null')\n"

        return execution_code

    def _parse_result(self, result) -> Any:
        """Parse execution result."""
        try:
            # Handle WASM Result objects
            if hasattr(result, "text"):
                result_str = result.text
            elif hasattr(result, "output"):
                result_str = result.output
            else:
                result_str = str(result)

            if result_str.strip():
                return json.loads(result_str.strip())
            return None
        except json.JSONDecodeError:
            return result_str.strip() if result_str else None

    def _execute_with_restricted_python(self, code: str, start_time: float) -> SecureExecutionResult:
        """Execute code using RestrictedPython."""
        if compile_restricted is None:
            return SecureExecutionResult(
                success=False,
                error="RestrictedPython is not installed",
                execution_time=time.time() - start_time,
            )

        # Compile with restrictions
        compiled_code = compile_restricted(code, "<string>", "exec")
        if compiled_code is None:
            return SecureExecutionResult(
                success=False,
                error="Code contains restricted operations",
                execution_time=time.time() - start_time,
            )

        if np is None or pd is None:
            return SecureExecutionResult(
                success=False,
                error="numpy/pandas are required for RestrictedPython execution but are not installed",
                execution_time=time.time() - start_time,
            )

        # Create safe builtins with import enabled
        safe_builtins_with_import = safe_builtins.copy()
        safe_builtins_with_import["__import__"] = __import__
        safe_builtins_with_import["hasattr"] = hasattr
        # Common safe builtins used in analysis code
        safe_builtins_with_import["len"] = len
        safe_builtins_with_import["range"] = range
        safe_builtins_with_import["list"] = list
        safe_builtins_with_import["dict"] = dict
        safe_builtins_with_import["int"] = int
        safe_builtins_with_import["float"] = float
        safe_builtins_with_import["str"] = str
        safe_builtins_with_import["bool"] = bool
        safe_builtins_with_import["_apply_"] = lambda f, *args, **kwargs: f(*args, **kwargs)

        restricted_globals = {
            "__builtins__": safe_builtins_with_import,
            "__name__": "__main__",
            # Use RestrictedPython's PrintCollector
            "_print_": PrintCollector,
            # Essential guards
            "_getattr_": safer_getattr,
            "_getitem_": default_guarded_getitem,
            "_getiter_": iter,
            "_unpack_sequence_": guarded_unpack_sequence,
            "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
            "_write_": lambda x: x,
            # Pre-import safe modules
            "pandas": pd,
            "pd": pd,
            "numpy": np,
            "np": np,
            "json": json,
            "math": math,
            "statistics": statistics,
            "datetime": datetime,
            "timedelta": timedelta,
        }

        # Capture output
        old_stdout = sys.stdout
        captured_output = io.StringIO()
        sys.stdout = captured_output

        try:
            exec(compiled_code, restricted_globals)
            # Collect output from PrintCollector
            try:
                output = captured_output.getvalue() or restricted_globals.get("_print", lambda: "")()
            except Exception:
                output = captured_output.getvalue()
            execution_time = time.time() - start_time

            # Try to get the result from the execution context
            result = restricted_globals.get("result")
            if result is None and "execute_analysis" in restricted_globals:
                with contextlib.suppress(Exception):
                    result = restricted_globals["execute_analysis"]()

            # Ensure output ends with a JSON of result so upstream can parse
            try:
                json_tail = json.dumps(result) if result is not None else "null"
                output = (output + ("\n" if output and not output.endswith("\n") else "")) + json_tail
            except Exception:
                pass

            return SecureExecutionResult(
                success=True,
                result=result,
                output=output,
                execution_time=execution_time,
            )

        except Exception as e:
            execution_time = time.time() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"RestrictedPython execution failed: {str(e)}",
                execution_time=execution_time,
            )
        finally:
            sys.stdout = old_stdout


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
    """

    # Default icon for all tools
    _default_icon = "beaker"

    def __init__(
        self,
        name: str,
        description: str,
        func: Callable[..., Any] | None = None,
        function_code: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        examples: list[dict[str, Any]] | None = None,
        param_descriptions: dict[str, str] | None = None,
        # Security options
        secure_execution: bool = True,
        execution_timeout: float = 10.0,
        # Retry configuration
        retry_strategy: RetryStrategy | None = None,
        max_retries: int | None = None,
        retry_delay: float | None = None,
        backoff_factor: float | None = None,
        retry_on_exceptions: list[type[Exception]] | None = None,
        max_retry_time: float | None = None,
        # Approval configuration
        approval_config: Optional["ApprovalConfig"] = None,
        # Source type for UI sidebar derivation
        source_type: str | None = None,
        **kwargs,
    ):
        """
        Initialize a Tool with a function to wrap.

        Args:
            name: Tool name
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
            examples: Usage examples
            param_descriptions: Parameter descriptions for schema generation
            secure_execution: Whether to use secure sandboxed execution
            execution_timeout: Timeout for secure execution
            retry_strategy: Retry strategy (NONE, FIXED, EXPONENTIAL)
            max_retries: Maximum number of retry attempts
            retry_delay: Initial delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: Specific exceptions that trigger retries
            max_retry_time: Maximum total time to spend retrying
            approval_config: Configuration for human approval requirements
            source_type: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
                Used by the conversation timeline builder to derive sources from tool outputs.
            **kwargs: Additional arguments passed to Executable
        """
        # Extract tool-specific kwargs before passing to parent
        self.sub_agent_instance = kwargs.pop("sub_agent_instance", None)
        self.callable_type = kwargs.pop("callable_type", ExecutionType.TOOL)
        provided_schema = kwargs.pop("args_schema", None)

        # Initialize Executable with shared functionality
        super().__init__(name=name, description=description, icon=icon, icon_type=icon_type, **kwargs)

        # Generate unique ID for this tool
        self._id = str(uuid.uuid4())

        # Tool-specific attributes
        self.func = func
        self.function_code = function_code
        self.tags = tags or []
        self.group = group
        self.icon_color = icon_color
        self.icon_variant = icon_variant
        self.animation_type = animation_type
        self.examples = examples or []
        self.param_descriptions = param_descriptions or {}

        # Security configuration
        self.secure_execution = secure_execution
        self.execution_timeout = execution_timeout
        self._secure_executor = None

        # Retry configuration
        self.retry_strategy = retry_strategy or RetryStrategy.NONE
        self.max_retries = max_retries if max_retries is not None else 3
        self.retry_delay = retry_delay if retry_delay is not None else 0.5
        self.backoff_factor = backoff_factor if backoff_factor is not None else 2.0
        self.retry_on_exceptions = retry_on_exceptions
        self.max_retry_time = max_retry_time

        # Approval configuration
        self.approval_config = approval_config

        # Source type for UI sidebar derivation (e.g., "emails", "meetings", "web")
        self.source_type = source_type

        # Validate function or code
        if self.func is None and self.function_code is None:
            raise ValueError("Tool requires either a function or function_code")

        # Initialize secure executor if needed
        if self.secure_execution and self.function_code:
            self._secure_executor = SecureExecutor(timeout=self.execution_timeout)

        # Analyze function if provided
        if self.func:
            self._is_async = inspect.iscoroutinefunction(self.func)
        else:
            self._is_async = False

        # Cache signature/param info once to avoid repeated inspect.signature calls.
        self._has_params = False
        self._param_names: list[str] = []
        if self.func:
            try:
                sig = inspect.signature(self.func)
                params = [
                    p
                    for p in sig.parameters.values()
                    if p.name not in ("self", "cls")
                    and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
                ]
                self._param_names = [p.name for p in params]
                self._has_params = len(self._param_names) > 0
            except (TypeError, ValueError):
                # Treat unknown signature as "has params" so we don't silently skip validation.
                self._has_params = True

        # Use provided schema or generate from function signature
        if provided_schema is not None:
            if isinstance(provided_schema, dict):
                # UI-created tools may provide an OpenAI/JSON-schema-like args dict.
                # Convert it to a Pydantic model so validation is consistently enforced.
                converted = create_model_from_openai_schema(
                    provided_schema, model_name=f"{name}ParametersFromSchema"
                )
                self.args_schema = converted
            else:
                self.args_schema = provided_schema
        else:
            # Generate schema from function signature
            self.args_schema = self._generate_schema()

        # Infer content type from return type annotation
        self.inferred_content_type = self._infer_content_type()

        # Setup retry configuration
        self._retry_config = self._setup_retry_config()

    def _generate_schema(self) -> type | None:
        """Generate parameter schema from function signature."""
        if not self.func:
            return None

        try:
            return create_model_from_signature(
                func=self.func,
                func_name=self.func.__name__,
                param_descriptions=self.param_descriptions,
            )
        except Exception as e:
            logger.warning(f"Failed to generate schema for tool '{self.name}': {e}")
            return None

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
                    if hasattr(origin, "__name__"):
                        return origin.__name__
                return type_str

        except Exception as e:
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
                details={"provided_args": args},
            )

        try:
            return validate_parameters_clean(
                args=args, param_model=self.args_schema, tool_name=self.name
            )

        except Exception as validation_error:
            # Enhance error with context for LLM recovery
            # Get available tools for suggestions (if we have access to agent)
            available_tools = getattr(self, "_available_tools", None)

            enhanced_error = enhance_tool_error_for_llm(
                error=validation_error,
                tool_name=self.name,
                inputs=args,
                execution_id=f"validate_{self.name}",
                available_tools=available_tools,
            )

            logger.error(
                f"Parameter validation failed for tool '{self.name}'",
                extra={
                    "tool_name": self.name,
                    "provided_args": args,
                    "error_type": type(validation_error).__name__,
                    "error_message": str(validation_error),
                },
            )

            raise enhanced_error

    def set_available_tools(self, available_tools: list[str]) -> None:
        """
        Set the list of available tools for error context.

        This is used by the error propagation system to suggest alternative tools.
        """
        self._available_tools = available_tools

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
            },
        }

    def get_examples(self) -> list[dict[str, Any]]:
        """Return examples of using this tool."""
        return self.examples

    def get_tool_definition(self) -> dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.

        This uses AISuite-style clean schema generation.
        """
        try:
            if self.args_schema:
                parameters = get_parameter_schema_clean(self.args_schema)
            else:
                parameters = {"type": "object", "properties": {}, "required": []}

            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": parameters,
                },
            }
        except Exception as e:
            logger.warning(f"Failed to generate tool definition for tool '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            }

    @property
    def input_schema_openai(self) -> dict[str, Any]:
        """Get OpenAI schema for compatibility."""
        tool_def = self.get_tool_definition()
        return tool_def["function"]["parameters"]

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
        input: str,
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
        # Create enhanced metadata if not provided
        if metadata is None:
            metadata = EventMetadata(
                icon=self.icon,
                display_name=self.name,
                description=self.description,
                content_type=self.inferred_content_type,
                icon_color=self.icon_color,
            )

        # Call the parent run method with enhanced metadata
        async for event in super().run(
            input=input,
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
        """Tools have TOOL role."""
        return ExecutionType.TOOL

    async def _execute_with_retry(self, validated_args: dict[str, Any], context: ExecutionContext) -> Any:
        """Execute the function with retry logic and security."""

        async def execute_function():
            # Use secure execution if configured and function code is available
            if self.secure_execution and self.function_code and self._secure_executor:
                return await self._execute_securely(validated_args, context)
            elif self.func:
                return await self._execute_function_directly(validated_args, context)
            else:
                raise ValueError("No function or function code available for execution")

        async def execute_with_timeout():
            try:
                # Use the unified executable-level timeout budget (default 300s).
                return await asyncio.wait_for(execute_function(), timeout=float(self.timeout))
            except asyncio.TimeoutError as e:
                raise ToolExecutionError(
                    message=f"Tool execution timed out after {self.timeout} seconds",
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"execute_{self.name}",
                    is_retryable=False,
                    error_type="TIMEOUT",
                    details={"timeout_seconds": self.timeout},
                ) from e

        # Execute with retry if enabled
        if self._retry_config["retry_enabled"]:
            try:
                return await RetryManager.execute_with_retry(execute_with_timeout, self._retry_config)
            except Exception as e:
                # Enhance error with context for LLM recovery
                available_tools = getattr(self, "_available_tools", None)

                # Create or enhance the error
                if not isinstance(e, ToolExecutionError):
                    error_type = "TIMEOUT" if isinstance(e, asyncio.TimeoutError) else None
                    execution_error = ToolExecutionError(
                        message=str(e),
                        tool_name=self.name,
                        inputs=validated_args,
                        execution_id=f"execute_{self.name}",
                        is_retryable=False,
                        error_type=error_type,
                    )
                    execution_error.__cause__ = e
                else:
                    execution_error = e

                enhanced_error = enhance_tool_error_for_llm(
                    error=execution_error,
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"execute_{self.name}",
                    available_tools=available_tools,
                )

                logger.error(
                    f"Tool '{self.name}' failed after retries",
                    extra={
                        "tool_name": self.name,
                        "function_name": self.func.__name__ if self.func else "unknown",
                        "retry_attempts": self._retry_config.get("max_attempts", 1) - 1,
                        "retry_strategy": (self.retry_strategy.value if self.retry_strategy else "none"),
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                        "secure_execution": self.secure_execution,
                    },
                )

                raise enhanced_error
        else:
            try:
                return await execute_with_timeout()
            except asyncio.CancelledError:
                raise
            except ToolError:
                raise
            except Exception as e:
                error_type = "TIMEOUT" if isinstance(e, asyncio.TimeoutError) else "EXECUTION_ERROR"
                execution_error = ToolExecutionError(
                    message=str(e),
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"execute_{self.name}",
                    is_retryable=False,
                    error_type=error_type,
                )
                execution_error.__cause__ = e
                raise enhance_tool_error_for_llm(
                    error=execution_error,
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"execute_{self.name}",
                    available_tools=getattr(self, "_available_tools", None),
                ) from e

    async def _execute_securely(self, validated_args: dict[str, Any], context: ExecutionContext) -> Any:
        """Execute function code securely in sandbox."""
        if not self.function_code:
            raise ValueError("No function code available for secure execution")

        if not self._secure_executor:
            raise ValueError("No secure executor available for secure execution")

        # Extract function name from code
        function_name = self._extract_function_name(self.function_code)

        # Convert args to tuple and kwargs
        args = ()
        kwargs = validated_args

        # Execute in thread pool to avoid blocking
        loop = asyncio.get_running_loop()

        def execute_sync():
            # Type assertion - we've already checked these are not None above
            assert self._secure_executor is not None
            assert self.function_code is not None
            return self._secure_executor.execute_securely(self.function_code, function_name, args, kwargs)

        # Execute in thread pool with proper cleanup
        try:
            result = await run_with_timeout(
                execute_sync,
                timeout=float(self.execution_timeout),
                timeout_type="general",
                wrap_errors=False,
            )

            if not result.success:
                raise ToolExecutionError(
                    message=f"Secure execution failed: {result.error}",
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=f"secure_execute_{self.name}",
                    is_retryable=False,
                    error_type="SECURE_EXECUTION_ERROR",
                )

            logger.debug(f"Tool '{self.name}' executed securely in {result.execution_time:.3f}s")
            return result.result

        except asyncio.TimeoutError as e:
            raise ToolExecutionError(
                message=f"Tool execution timed out after {self.execution_timeout} seconds",
                tool_name=self.name,
                inputs=validated_args,
                execution_id=f"secure_execute_{self.name}",
                is_retryable=False,
                error_type="TIMEOUT",
                details={"timeout_seconds": self.execution_timeout},
            ) from e
        except asyncio.CancelledError:
            raise

    async def _execute_function_directly(self, validated_args: dict[str, Any], context: ExecutionContext) -> Any:
        """Execute function directly (non-secure)."""
        if not self.func:
            raise ValueError("No function available for direct execution")

        # For sub-agent wrappers, pass context parameters so the sub-agent has
        # the necessary information for execution and DB persistence.
        if self.callable_type == ExecutionType.SUB_AGENT:
            validated_args = {
                **validated_args,
                "wrapper_call_id": context.call_id,
                "parent_call_id": context.parent_call_id,
                "root_call_id": context.root_call_id,
                "conversation_id": context.conversation_id,
                "message_id": context.message_id,
                "verbose": context.verbose,
            }

        # Execute function
        if self._is_async:
            if not self._has_params:
                return await self.func()
            else:
                return await self.func(**validated_args)
        else:
            if not self._has_params:
                return self.func()
            else:
                return self.func(**validated_args)

    def _extract_function_name(self, code: str) -> str:
        """Extract function name from code."""
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    return node.name
            raise ValueError("No function definition found in code")
        except Exception as e:
            raise ValueError(f"Failed to extract function name: {e}")

    def _assess_risk_level(self, validated_args: dict[str, Any]) -> "RiskLevel":
        """
        Assess the risk level of tool execution based on arguments.

        This is a basic implementation that can be extended with more sophisticated
        risk assessment logic.

        Args:
            validated_args: Tool arguments

        Returns:
            Risk level as RiskLevel enum
        """
        # Enhanced risk assessment
        high_risk_keywords = [
            "delete",
            "remove",
            "drop",
            "destroy",
            "kill",
            "terminate",
            "truncate",
            "admin",
            "root",
            "sudo",
            "production",
            "deploy",
            "execute",
            "exec",
        ]
        medium_risk_keywords = [
            "update",
            "modify",
            "change",
            "alter",
            "send",
            "post",
            "put",
            "write",
            "save",
            "upload",
            "download",
            "api",
            "request",
            "file",
        ]

        # Check tool name, description, and arguments for risk keywords
        tool_text = f"{self.name} {self.description or ''} {json.dumps(validated_args)}".lower()

        for keyword in high_risk_keywords:
            if keyword in tool_text:
                return RiskLevel.HIGH

        for keyword in medium_risk_keywords:
            if keyword in tool_text:
                return RiskLevel.MEDIUM

        return RiskLevel.LOW

    def requires_approval(self) -> bool:
        """Check if this tool requires approval."""
        return self.approval_config is not None and self.approval_config.enabled

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """
        Execute the wrapped function using Executable protocol.

        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            **kwargs: Additional parameters (e.g., model_override, temperature_override) - ignored for tools

        Yields:
            Event.delta with progress updates and final result
        """
        args = parse_tool_input_to_args(
            tool_name=self.name,
            raw_input=input,
            args_model=self.args_schema,
        )

        # Validate parameters against schema if available
        if self._has_params:
            try:
                validated_args = self.validate_parameters(args)
                logger.debug(f"Tool '{self.name}' parameters validated successfully")
            except ToolError:
                raise
        else:
            # No parameters expected or no schema available
            validated_args = args

        # Handle approval requirement if configured.
        #
        # NOTE: When the parent execution runs with verbose=False, the API is expected to
        # suppress tool/sub-agent events from the client. In that mode, we cannot block
        # waiting for an approval response the client will never see. We bypass approvals
        # and continue execution.
        if self.approval_config and self.approval_config.enabled and not context.verbose:
            # Treat as bypassed: proceed without emitting approval events.
            pass
        elif self.approval_config and self.approval_config.enabled:
            mgr = get_approval_manager()
            timeout = int(getattr(self.approval_config, "timeout_seconds", 300))

            # Create and register the approval request with the manager (streaming-friendly)
            approval_request = ApprovalRequest(
                tool_id=self.id,
                tool_name=self.name,
                arguments=validated_args,
                description=self.description,
                risk_level=self._assess_risk_level(validated_args),
                conversation_id=context.conversation_id,
                user_id=getattr(context, "user_id", None),
                agent_name=getattr(context, "agent_name", None),
                call_id=context.call_id,
                session_id=getattr(context, "session_id", None),
                timeout_seconds=timeout,
                allowed_approvers=getattr(self.approval_config, "allowed_approvers", None),
                require_reason=getattr(self.approval_config, "require_reason_on_denial", True),
            )

            mgr.pending_requests[approval_request.id] = approval_request
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            mgr.response_futures[approval_request.id] = future
            mgr.timeout_tasks[approval_request.id] = asyncio.create_task(
                mgr._handle_request_timeout(approval_request.id, timeout)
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
                    "arguments": validated_args,
                    "timeout": timeout,
                    "conversation_id": context.conversation_id,
                    "call_id": context.call_id,
                },
                metadata=EventMetadata(
                    icon=self.icon or getattr(self, "_default_icon", None),
                    display_name=f"{self.name}",
                    description="Waiting for approval…",
                    content_type="approval",
                ),
                seq=context.next_seq(),
            )

            # Await decision
            response = await future
            if response.status == ApprovalStatus.DENIED:
                with contextlib.suppress(Exception):
                    yield Event(
                        type=EventType.APPROVAL_DENIED,
                        call_id=context.call_id,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        content={
                            "id": approval_request.id,
                            "tool_name": self.name,
                            "reason": getattr(response, "reason", "Approval denied"),
                            "approver": getattr(response, "approver", "Unknown"),
                        },
                        metadata=EventMetadata(
                            icon=self.icon or getattr(self, "_default_icon", None),
                            display_name=f"{self.name}",
                            description="Approval denied",
                            content_type="approval",
                        ),
                        seq=context.next_seq(),
                    )
                raise ToolExecutionError(
                    message=f"Approval denied for tool '{self.name}' by {getattr(response, 'approver', 'Unknown')}",
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=context.call_id,
                    is_retryable=False,
                    error_type="APPROVAL_DENIED",
                    details={
                        "approval_request_id": approval_request.id,
                        "approver": getattr(response, "approver", "Unknown"),
                        "reason": getattr(response, "reason", None),
                    },
                )
            elif response.status == ApprovalStatus.TIMEOUT:
                raise ToolExecutionError(
                    message=f"Approval request timed out for tool '{self.name}'",
                    tool_name=self.name,
                    inputs=validated_args,
                    execution_id=context.call_id,
                    is_retryable=False,
                    error_type="APPROVAL_TIMEOUT",
                    details={"approval_request_id": approval_request.id, "timeout_seconds": timeout},
                )
            else:
                # Approved / bypassed
                with contextlib.suppress(Exception):
                    yield Event(
                        type=EventType.APPROVAL_APPROVED,
                        call_id=context.call_id,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        content={
                            "id": approval_request.id,
                            "tool_name": self.name,
                            "approver": getattr(response, "approver", "System"),
                            "auto_approved": getattr(response, "auto_approved", False),
                        },
                        metadata=EventMetadata(
                            icon=self.icon or getattr(self, "_default_icon", None),
                            display_name=f"{self.name}",
                            description="Approval granted",
                            content_type="approval",
                        ),
                        seq=context.next_seq(),
                    )

        # Execute function with retry logic and security
        try:
            result = await self._execute_with_retry(validated_args, context)
        except Exception as e:
            logger.error(f"Tool '{self.name}' execution failed: {e}")
            # Re-raise the exception to let the caller handle it
            raise

        final_content = None
        # If the wrapped function returned an async generator, stream it
        if inspect.isasyncgen(result):
            string_chunks = []
            final_object = None
            async for chunk in result:
                # If the chunk is already an Event, forward it directly
                if isinstance(chunk, Event):
                    # For sub-agent wrappers, the sub-agent now uses the wrapper's call_id
                    # directly, so events with call_id == context.call_id are the sub-agent's
                    # own content (DELTAs). Nested tool events have different call_ids.
                    
                    # Capture result from END events for final_content
                    if chunk.type == EventType.END and isinstance(chunk.content, dict):
                        inner_result = chunk.content.get("result")
                        if inner_result is not None:
                            if isinstance(inner_result, (dict, list)):
                                final_object = inner_result
                            else:
                                string_chunks.append(str(inner_result))
                    
                    # Forward events, ensuring root_call_id consistency
                    yield replace(
                        chunk,
                        root_call_id=context.root_call_id,
                    )
                else:
                    # Otherwise, wrap raw content in Event.delta
                    if isinstance(chunk, (dict, list)):
                        final_object = chunk  # Store the final object
                    else:
                        string_chunks.append(str(chunk))

                    yield Event.delta(
                        call_id=context.call_id,
                        content=tool_result_to_jsonable(chunk),
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=context.next_seq(),
                    )

            # Use final object if we have one, otherwise concatenate strings
            if final_object is not None:
                final_content = final_object
            elif string_chunks:
                final_content = "".join(string_chunks)
            else:
                final_content = ""
        else:
            # Single result
            final_content = result

        # For non-streaming tools, yield the result as a single delta
        # Streaming tools already yielded their chunks above
        if not inspect.isasyncgen(result):
            yield Event.delta(
                call_id=context.call_id,
                content=tool_result_to_jsonable(final_content),
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

    def to_dict(self) -> dict[str, Any]:
        """
        Convert tool to dictionary with metadata.

        Returns:
            Dictionary with tool information including parameters and configuration
        """
        base_dict = super().to_dict()

        # Get parameter schema information
        parameters = {}
        try:
            if self.args_schema:
                schema = self.args_schema.model_json_schema()
                parameters = {
                    "type": "object",
                    "properties": schema.get("properties", {}),
                    "required": schema.get("required", []),
                }
        except Exception:
            parameters = {}

        # Get examples safely
        examples = []
        try:
            examples = self.get_examples()
        except Exception:
            examples = []

        return {
            **base_dict,
            "id": self.id,
            "parameters": parameters,
            "group": getattr(self, "group", None),
            "tags": getattr(self, "tags", []),
            "examples": examples,
            "secure_execution": getattr(self, "secure_execution", False),
            "execution_timeout": getattr(self, "execution_timeout", 10.0),
            "retry_strategy": getattr(self, "retry_strategy", None),
            "max_retries": getattr(self, "max_retries", 3),
            "source_type": getattr(self, "source_type", None),
        }


# Utility functions for secure tool registration
def create_secure_tool_from_code(name: str, description: str, function_code: str, **kwargs) -> Tool:
    """
    Create a secure tool from function code.

    Args:
        name: Tool name
        description: Tool description
        function_code: Python function code
        **kwargs: Additional tool options

    Returns:
        Tool instance with secure execution enabled
    """
    return Tool(
        name=name,
        description=description,
        function_code=function_code,
        secure_execution=True,
        **kwargs,
    )


def extract_function_securely(code: str, function_name: str | None = None) -> Callable:
    """
    Extract a function from code for tool registration.

    This is used by the tool registration endpoint to safely extract functions
    from user-provided code.

    Args:
        code: Python code containing function definition
        function_name: Optional specific function name to extract

    Returns:
        Callable function that can be used with Tool
    """
    # Parse the code to find function definitions
    try:
        tree = ast.parse(code)
        functions = []

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                functions.append(node.name)

        if not functions:
            raise ValueError("No function definition found in provided code")

        # If specific function name is provided, use it
        if function_name:
            if function_name not in functions:
                raise ValueError(f"Function '{function_name}' not found in code")
            target_function = function_name
        else:
            # Use the first function found
            target_function = functions[0]

        # Create a wrapper function that will be used with secure execution
        def secure_function_wrapper(*args, **kwargs):
            """Wrapper function - actual execution will be handled by Tool's secure execution."""
            # This function is just a placeholder - the actual execution
            # will be handled by the Tool's secure execution system
            raise NotImplementedError("This function should be executed via Tool's secure execution")

        # Set function metadata
        secure_function_wrapper.__name__ = target_function
        secure_function_wrapper.__doc__ = f"Secure wrapper for {target_function} function"

        return secure_function_wrapper

    except SyntaxError as e:
        raise ValueError(f"Invalid Python syntax in function code: {e}")
    except Exception as e:
        raise ValueError(f"Failed to extract function from code: {e}")
