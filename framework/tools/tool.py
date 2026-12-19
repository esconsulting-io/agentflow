"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, OpenAI integration, and secure execution.
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
import contextlib
import copy
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
import inspect
import json
import time
from typing import (
    Annotated,
    Any,
    Literal,
    Optional,
    Protocol,
    cast,
    get_type_hints,
    runtime_checkable,
)
import uuid

from pydantic import BaseModel, TypeAdapter, ValidationError as PydanticValidationError

from framework.agent_lab.tool_behavior import recorded_tool_replay_active, take_recorded_tool_call
from framework.approval_config import ApprovalConfig
from framework.artifact_authoring import current_artifact_authoring_scope
from framework.artifacts.artifact_service import ArtifactService
from framework.artifacts.child_drafts import child_scope_live_payload
from framework.artifacts.defaults import ProgressPhraseInput, normalize_progress_phrases
from framework.artifacts.json_contract import json_values_equal
from framework.artifacts.result_preview import _ClientBoundedToolResult, bounded_tool_result_to_jsonable
from framework.artifacts.type_names import validate_required_artifact_types
from framework.base_client import set_client_dependencies
from framework.catalog.reserved_parameters import (
    RESERVED_TOOL_EXECUTION_PARAM_NAMES,
    _reserved_param_error,
    reject_reserved_tool_parameters,
)
from framework.citations.egress import expand_citation_arguments
from framework.connections.requirements import Connection, normalize_connection_requirements
from framework.context.tool_context import (
    apply_tool_approval_policy,
    get_tool_approval_policy,
    is_interactive_client,
)
from framework.database.connection import get_current_tenant
from framework.database.job_control import job_claim
from framework.datasets import DatasetContractError
from framework.evals.attempt import verify_eval_attempt
from framework.evals.context import live_tool_scope
from framework.evals.environments import EvalEnvironmentAttemptPhase
from framework.evals.tool_behavior import blocks_live_tool, find_tool_mock
from framework.exceptions import MalformedSchemaError, ToolError, ToolExecutionError, ToolValidationError
from framework.execution import dispatch_wait_queries
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.executable import Executable
from framework.execution.trace_phases import TracePhase, queue_trace_phase_persistence
from framework.execution_contract import (
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
    ExecutionType,
)
from framework.goals.outbound_actions import enforce_unattended_goal_outbound_policy
from framework.installation.tool_runtime_policy import require_tool_runtime_enabled
from framework.integrations.dependency_metadata import (
    ToolIntegrationDependency,
    ToolIntegrationDependencyInput,
)
from framework.integrations.failure_actions import best_effort_integration_action, clear_integration_transport_failures
from framework.integrations.tool_dependencies import IntegrationToolDependency
from framework.live_content import validate_live_stream_content_type
from framework.models.approval_models import ApprovalStatus, RequiredApproval
from framework.models.events import USER_INTERACTION_EVENT_TYPES, USER_INTERACTION_WAIT_TERMINAL_EVENTS
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    ensure_owned_seq_capacity,
)
from framework.observability.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.security.redaction import redact_text, redact_value
from framework.skills.validation import validate_required_skill_names
from framework.tool_arguments import (
    compact_tool_schema,
    create_model_from_openai_schema,
    create_model_from_signature,
    get_parameter_schema_clean,
    parse_tool_input_to_args,
    validate_parameters_clean,
)
from framework.tool_auth import ToolAuth, validate_tool_execution_policy
from framework.tool_catalog import validate_tool_source
from framework.tools import _execution
from framework.tools._execution import _UNSET, _is_async_iterable_result, _Sentinel
from framework.tools.approval_dispatch_waits import approval_policy_for_dispatch
from framework.tools.argument_locks import (
    SystemValueBinding,
    address_locked_argument_refusal,
    apply_locked_arguments,
    conceal_bound_values,
    framework_filled_arguments,
    shown_locked_arguments,
)
from framework.tools.chat_only import require_chat_only_tool_allowed
from framework.tools.content_trust import UNTRUSTED_EXTERNAL, untrusted_content_label
from framework.tools.datasets import canonical_dataset_result
from framework.tools.executable_approval import (
    approval_terminal_payload_from_event,
    handle_executable_approval_workflow,
)
from framework.tools.execution_safety import (
    ConfirmationOutcome,
    ToolOperation,
    record_confirmation_outcome,
    record_untrusted_content,
    require_execution_safety,
    validate_directory_fields,
    validate_tool_operation,
)
from framework.tools.integration_dependencies import (
    integration_dependencies_to_dicts,
    resolve_tool_dependencies,
)
from framework.tools.operation_receipts import ToolSideEffects, operation_key
from framework.tools.parameter_type_hints import build_parameter_type_hints
from framework.tools.progress import persist_live_stream_delta
from framework.tools.result_summarizers import dataset_declaration
from framework.tools.runtime_context import ToolRuntimeContext, tool_runtime_scope
from framework.tools.type_hints import _resolve_tool_type_hints
from framework.utils.serialization import safe_json_serialize

logger = get_logger()
ToolRuntimeVisibility = Literal["always", "goal_mode", "direct_only"]
ToolResultCacheMode = Literal["never", "threshold", "always"]
ToolConcurrencyMode = Literal["bounded", "coordination"]
TOOL_RUNTIME_VISIBILITY_ALWAYS = "always"
TOOL_RUNTIME_VISIBILITY_GOAL_MODE = "goal_mode"
TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY = "direct_only"
TOOL_RUNTIME_VISIBILITY_VALUES = frozenset(
    {
        TOOL_RUNTIME_VISIBILITY_ALWAYS,
        TOOL_RUNTIME_VISIBILITY_GOAL_MODE,
        TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY,
    }
)
TOOL_RESULT_CACHE_MODES = frozenset({"never", "threshold", "always"})
RETIRED_TOOL_RUN_CONTEXT_PARAMS = frozenset(
    {
        "request_context",
        "model",
        "temperature",
        "max_tokens",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "reasoning",
        "reasoning_effort",
        "include_reasoning",
        "mcp_use_user_credential",
    }
)


_SAFETY_OUTCOMES: dict[str, ConfirmationOutcome] = {
    TERMINAL_OUTCOME_APPROVAL_DENIED: "denied",
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT: "timed_out",
    TERMINAL_OUTCOME_USER_STOPPED: "cancelled",
}


def _safety_outcome(approval_terminal_payload: dict[str, Any] | None) -> ConfirmationOutcome:
    """How the user answered a safety confirmation: approved unless the approval gate ended the call."""
    if approval_terminal_payload is None:
        return "approved"
    return _SAFETY_OUTCOMES[approval_terminal_payload["terminal_outcome"]]


def _noninteractive_prompt_tool_error(
    *,
    tool_name: str,
    call_id: str | None,
) -> ToolExecutionError:
    return ToolExecutionError(
        message=f"Tool '{tool_name}' requires user interaction, but this caller cannot answer in-turn prompts.",
        tool_name=tool_name,
        execution_id=call_id,
        is_retryable=False,
        error_type="HEADLESS_USER_INTERACTION_REQUIRED",
        details={
            "show_prompt_to_user": True,
        },
    )


# Runs before the approval wait. It may raise to refuse the call, may return an ``approval_preview`` JSON object
# (e.g. resolved recipients) that the approval event carries, or may return ``RequiredApproval`` to require the
# user's approval for this one call.
PreApprovalCheck = Callable[[dict[str, Any], ToolRuntimeContext], Awaitable["dict[str, Any] | RequiredApproval | None"]]


# The executor control every tool reserves: an async-capable tool's schema offers ``blocking`` and the tool executor
# reads it to choose background execution. No tool definition may declare it.
STRICT_TOOL_RUNTIME_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "call_id",
        "cancellation_token",
        "conversation_history",
        "conversation_id",
        "credentials",
        "message_id",
        "parent_call_id",
        "request_context",
        "root_call_id",
        "tenant_id",
    }
)


def _bounded_live_payload_to_jsonable(value: Any, content_type: str | None) -> Any:
    if content_type and isinstance(value, BaseModel):
        value = value.model_dump(mode="json", exclude_none=True)
    return bounded_tool_result_to_jsonable(value)


def _validate_model_has_no_reserved_params(tool_name: str, schema: Any) -> None:
    model_fields = getattr(schema, "model_fields", None)
    if not isinstance(model_fields, Mapping):
        return
    for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
        if param_name in model_fields:
            raise _reserved_param_error(tool_name, param_name)


@runtime_checkable
class _AsyncCloseable(Protocol):
    def aclose(self) -> Awaitable[None]: ...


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
    - Secure execution of JavaScript function code in the SugarBun sandbox

    Return Type Contract:
        Tools may return any of these types:
        - JSON-serializable value (dict, list, str, int, float, bool, None)
        - AsyncGenerator/AsyncIterator yielding live progress/result deltas, then one terminal JSON-serializable value
        - AsyncGenerator yielding Event objects (forwarded directly as typed events)
        - Pydantic BaseModel (automatically serialized via model_dump)

        All returns are serialized via safe_json_serialize() before
        being emitted as Event.delta content.

        ``ToolProgress`` chunks yielded from an async generator are persisted
        as live inline progress while the tool request is still running.
        ``show_in_panel`` only controls whether a sidebar panel opens.
        Streaming tools must yield at most one non-live terminal result. Live
        chunks are identified by ``ToolProgress``/``ToolResultDelta`` content
        types; any additional plain dict/list/string/object chunk is rejected
        instead of being silently ignored or treated as "last wins".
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
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        param_descriptions: dict[str, str] | None = None,
        # Security options
        secure_execution: bool = True,
        sandbox_mode: str = "auto",
        execution_timeout: float = 10.0,
        # Approval configuration
        approval_config: Optional["ApprovalConfig"] = None,
        # Deterministic checks that must pass before an approval is requested (and again when the call runs)
        pre_approval_check: "PreApprovalCheck | None" = None,
        # Source label for timeline/sidebar derivation
        timeline_source: str | None = None,
        # Catalog lifecycle owner
        source: str = "system",
        # Promote user-interaction prompts from this tool to users
        show_prompt_to_user: bool = False,
        # Control visibility of this tool's container in the timeline
        show_in_timeline: bool = True,
        # Auto-open this tool's display in the sidebar panel on execution
        show_in_panel: bool = False,
        # Whether stale payloads from this tool are evicted from in-memory history.
        evictable: bool = False,
        # Whether full results are cached never, above the size threshold, or always.
        cache: ToolResultCacheMode = "never",
        # Registered client singleton names this tool depends on.
        client_dependencies: list[str] | tuple[str, ...] | set[str] | None = None,
        # First-party provider integrations this tool can use.
        integration_dependencies: Sequence[ToolIntegrationDependencyInput] | None = None,
        # Connected accounts the tool calls providers with (``requires=``); reached only through runtime.connections.
        connection_requirements: Sequence[Connection] | None = None,
        # What the tool does to the world (read, write or egress) and the parameters that hold a write's targets.
        operation: ToolOperation = "read",
        targets: Sequence[str] = (),
        # Result paths of a workspace directory lookup that hold member ids able to bind egress targets.
        directory_fields: Sequence[str] = (),
        # Optional metadata for tools that call an LLM internally.
        llm_usage: dict[str, Any] | None = None,
        # Developer-facing execution policy; auth and runtime_visibility are validated (stored MCP values are str).
        auth: str | None = None,
        supports_async: bool = False,
        concurrency: ToolConcurrencyMode = "bounded",
        parallel_safe: bool = False,
        side_effects: ToolSideEffects = "unclassified",
        runtime_visibility: str | None = TOOL_RUNTIME_VISIBILITY_ALWAYS,
        # Whether the tool only acts on sub-agents the calling agent delegates to.
        requires_sub_agents: bool = False,
        # Artifact types the tool produces; the tool is offered only when all are available to the run.
        required_artifacts: Sequence[str] = (),
        # Skills that teach the tool's workflow; runs that offer the tool include them, and ``load_skill``.
        required_skills: Sequence[str] = (),
        # Whether the tool only works inside a background (non-blocking) delegated run.
        requires_background_run: bool = False,
        # When a call needs the user's approval although the tool declares none (its pre_approval_check
        # returns RequiredApproval), in plain words for approval previews and authoring.
        approval_condition: str | None = None,
        # False: never offered to, nor run by, an automated (unattended workflow) run.
        automated_runs: bool = True,
        # Declarative inline progress copy — auto-rotated on a background timer.
        progress_updates: Sequence[ProgressPhraseInput] = (),
        # Pure pre-I/O argument check; eval-environment mocks run it before lookup.
        argument_validator: Callable[[dict[str, Any]], object] | None = None,
        args_schema: dict[str, Any] | type[BaseModel] | None = None,
        verbose: bool = False,
        timeout: float | None = None,
        enable_metrics: bool = True,
        *,
        async_execution: Literal["worker", "native"] = "worker",
    ):
        """
        Initialize a Tool with a function to wrap.

        Args:
            name: Tool name
            label: UI-friendly display label (defaults to name)
            description: Tool description
            func: Function to wrap (sync or async)
            function_code: JavaScript module source executed in the SugarBun sandbox (optional)
            tags: Tags for categorization
            group: Group for organization
            icon: Icon identifier for UI display
            icon_color: Optional color for the icon (e.g., "blue", "red", "green")
            icon_variant: Icon variant (outline, solid)
            animation_type: Optional animation type for the icon
            param_descriptions: Parameter descriptions for schema generation
            secure_execution: Whether to use secure sandboxed execution
            sandbox_mode: "sugarbun" for JavaScript function code run in the SugarBun sandbox; "auto" for in-process
                functions
            execution_timeout: Timeout for secure execution
            approval_config: Configuration for user approval requirements
            pre_approval_check: Async check called with the call's typed arguments and runtime after validation and
                before any approval is requested; raising from it fails the call without an approval request.
            timeline_source: Type of sources this tool produces for UI (e.g., "emails", "meetings", "web").
                Used by the conversation timeline builder to derive sources from tool outputs.
            source: Catalog lifecycle owner (system, mcp_server, toolkit, or custom).
            show_prompt_to_user: Whether user-interaction prompt events from this tool
                are promoted to users in the timeline.
            show_in_timeline: Whether this tool's container appears in the timeline.
            concurrency: Bounded operations share root and tenant capacity. Coordination/control does not hold it.
            parallel_safe: Explicitly allow overlap with other qualified root operations; otherwise run exclusively.
            side_effects: Replay policy; idempotent bodies must deduplicate their own external operation.
            args_schema: Explicit parameter model or JSON Schema for persisted/sandboxed tools.
            verbose: Enable verbose executable output.
            timeout: Executable lifetime; defaults to the shared executable timeout.
            enable_metrics: Record executable request metrics.
        """
        # Initialize Executable with shared functionality
        super().__init__(
            name=name,
            description=description,
            label=label,
            icon=icon,
            verbose=verbose,
            timeout=timeout,
            enable_metrics=enable_metrics,
        )

        # Generate unique ID for this tool
        self._id = str(uuid.uuid4())
        self.version: int = 1
        self.updated_at: datetime | None = None

        # Tool-specific attributes
        self.func = func
        self.function_code = function_code
        self.label = label
        self.persistent_metadata: dict[str, Any] = {}

        self.source = validate_tool_source(source)
        self.tags = tags or []
        self.group = group
        self.icon_color = icon_color
        self.icon_variant = icon_variant
        self.animation_type = animation_type
        self.param_descriptions = param_descriptions or {}

        # Security configuration
        if sandbox_mode not in {"auto", "sugarbun"}:
            raise ValueError(f"Tool {name!r} sandbox_mode must be 'auto' or 'sugarbun'")
        self.secure_execution = secure_execution
        self.sandbox_mode = sandbox_mode
        self.execution_timeout = execution_timeout
        self.runtime_configuration: dict[str, Any] = {}

        # Approval configuration
        self.approval_config = approval_config
        self.pre_approval_check = pre_approval_check

        # Source type for UI sidebar derivation (e.g., "emails", "meetings", "web")
        self.timeline_source = timeline_source

        self.show_prompt_to_user = show_prompt_to_user
        self.show_in_timeline = show_in_timeline
        self.show_in_panel = show_in_panel
        self.evictable = evictable
        self.cache: ToolResultCacheMode = "never"
        self.configure_result_cache(cache)
        self.auth: ToolAuth | None = None
        self.supports_async = False
        self.configure_execution_policy(auth=auth, supports_async=supports_async)
        if async_execution not in {"worker", "native"} or (async_execution == "native" and not supports_async):
            raise ValueError("Native async execution requires supports_async=True")
        self.async_execution = async_execution
        self.configure_runtime_visibility(runtime_visibility)
        self.requires_sub_agents = requires_sub_agents
        if concurrency not in {"bounded", "coordination"}:
            raise ValueError("Tool concurrency must be bounded or coordination")
        self.concurrency = concurrency
        if type(parallel_safe) is not bool:
            raise ValueError("Tool parallel_safe must be a boolean")
        self.parallel_safe = parallel_safe
        if side_effects not in {"unclassified", "none", "idempotent", "once"}:
            raise ValueError("Tool side_effects must be unclassified, none, idempotent or once")
        self.side_effects: ToolSideEffects = side_effects
        self.required_artifacts = frozenset(
            validate_required_artifact_types(list(required_artifacts), owner_label=f"Tool {name!r}")
        )
        self.required_skills = frozenset(validate_required_skill_names(list(required_skills), max_count=None))
        self.requires_background_run = requires_background_run
        self.approval_condition: str | None = None
        self.automated_runs = True
        self.configure_unattended_contract(approval_condition=approval_condition, automated_runs=automated_runs)
        self.llm_usage = copy.deepcopy(llm_usage) if llm_usage is not None else None
        self.client_dependencies: tuple[str, ...] = ()
        set_client_dependencies(self, client_dependencies or ())
        self.connection_requirements: tuple[Connection, ...] = normalize_connection_requirements(
            connection_requirements,
            owner_label=f"Tool {name!r}",
        )
        self.integration_dependencies: tuple[ToolIntegrationDependency, ...] = resolve_tool_dependencies(
            name, integration_dependencies, self.connection_requirements
        )
        self.toolkit_integration_dependencies: tuple[IntegrationToolDependency, ...] = ()

        # Declarative progress copy — normalized to ``ProgressPhrase`` once at
        # construction. The decorator may pass tuples/dicts for convenience.
        self.progress_updates = normalize_progress_phrases(progress_updates, owner_label=f"Tool {name!r}")
        self.argument_validator = argument_validator

        self._initialize_implementation(name)
        streams = self.func is not None and inspect.isasyncgenfunction(self.func)
        if self.connection_requirements and (not (self._is_async or streams) or self._runtime_param_name is None):
            raise MalformedSchemaError(
                f"Tool '{self.name}' declares requires= connections, so it must be an async function with a "
                "keyword-only ToolRuntimeContext parameter to reach them through runtime.connections"
            )
        operation_declaration = validate_tool_operation(
            tool_name=self.name,
            operation=operation,
            targets=targets,
            parameter_names=[name for name in self._param_names if name != self._runtime_param_name],
            connection_requirements=self.connection_requirements,
        )
        self.operation: ToolOperation = operation_declaration[0]
        self.targets: tuple[str, ...] = operation_declaration[1]
        self.directory_fields = validate_directory_fields(
            tool_name=self.name, operation=self.operation, directory_fields=directory_fields
        )

        # Use provided schema or generate from function signature. Only a signature-derived schema declares the
        # function's own parameter types, so only then does the call receive typed values instead of plain data.
        self._args_schema_from_signature = args_schema is None and self.sandbox_mode != "sugarbun"
        if args_schema is not None:
            if isinstance(args_schema, dict):
                # UI-created tools may provide an OpenAI/JSON-schema-like args dict.
                # Convert it to a Pydantic model so validation is consistently enforced.
                reject_reserved_tool_parameters(self.name, args_schema)
                converted = create_model_from_openai_schema(args_schema, model_name=f"{name}ParametersFromSchema")
                self.args_schema = converted
            else:
                _validate_model_has_no_reserved_params(self.name, args_schema)
                self.args_schema = args_schema
        else:
            if self.sandbox_mode == "sugarbun":
                self.args_schema = create_model_from_openai_schema(
                    {"type": "object", "properties": {}},
                    model_name=f"{name}ParametersFromSchema",
                )
            else:
                self.args_schema = self._generate_schema()

        if self._has_public_params and self.args_schema is None:
            raise MalformedSchemaError(
                f"Tool '{self.name}' declares public parameters but no parameter schema could be generated",
                details={"tool_name": self.name, "parameters": self._param_names},
            )

        # Infer content type from return type annotation
        self.inferred_content_type = self._infer_content_type()

    def _initialize_implementation(self, name: str) -> None:
        # Validate function or code
        if self.func is None and self.function_code is None and self.sandbox_mode != "sugarbun":
            raise ValueError("Tool requires either a function or function_code")
        if self.function_code and self.sandbox_mode != "sugarbun":
            raise ValueError(
                f"Tool {name!r} function_code runs only in the SugarBun sandbox; set sandbox_mode='sugarbun'"
            )

        if self.secure_execution and self.sandbox_mode == "sugarbun":
            # A sandboxed tool's call budget is its sandbox execution_timeout.
            self.timeout = float(self.execution_timeout)

        # Analyze function if provided
        if self.func:
            self._is_async = inspect.iscoroutinefunction(self.func)
        else:
            self._is_async = False

        self._analyze_function_signature()

    def _invalidate_openai_schema_cache(self) -> None:
        cache = cast(dict[str, Any], self.__dict__)
        for attr in (
            "_openai_parameters_schema",
            "_locked_parameter_schemas",
            "_tool_definition",
            "input_schema_openai",
            "parameter_type_hints",
        ):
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

    def configure_unattended_contract(self, *, approval_condition: str | None, automated_runs: bool) -> None:
        """Declare how the tool behaves when nobody is watching the run.

        ``approval_condition`` says, in plain words, when a call needs approval although the tool declares none
        (its ``pre_approval_check`` returns ``RequiredApproval``). ``automated_runs=False`` keeps the tool out of
        automated runs entirely.
        """
        if approval_condition is not None and (
            type(approval_condition) is not str
            or not approval_condition
            or approval_condition.strip() != approval_condition
        ):
            raise ValueError(f"Tool {self.name!r} approval_condition must be a non-empty exact string")
        if type(automated_runs) is not bool:
            raise ValueError(f"Tool {self.name!r} automated_runs must be a boolean")
        self.approval_condition = approval_condition
        self.automated_runs = automated_runs

    def configure_result_cache(self, mode: ToolResultCacheMode) -> None:
        """Validate and store the tool-owned result-cache policy."""
        if mode not in TOOL_RESULT_CACHE_MODES:
            raise ValueError(f"Tool {self.name!r} cache must be one of: always, never, threshold")
        self.cache = mode

    def _is_public_param_name(self, param_name: str) -> bool:
        return param_name not in RESERVED_TOOL_EXECUTION_PARAM_NAMES

    def _analyze_function_signature(self) -> None:
        """Cache the callable signature and validate the injected runtime contract."""
        self._has_params = False
        self._param_names: list[str] = []
        self._has_public_params = False
        self._runtime_param_name: str | None = None
        if self.func is None:
            return

        try:
            signature = inspect.signature(self.func)
        except (TypeError, ValueError):
            # Unknown signatures still require runtime argument validation.
            self._has_params = True
            self._has_public_params = True
            return

        if any(param.kind == param.VAR_KEYWORD for param in signature.parameters.values()):
            raise MalformedSchemaError(
                f"Tool '{self.name}' may not declare **kwargs; use an injected ToolRuntimeContext parameter"
            )

        type_hints = _resolve_tool_type_hints(self.name, self.func)
        params = [
            param
            for param in signature.parameters.values()
            if param.name not in ("self", "cls") and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
        ]
        self._param_names = [param.name for param in params]
        runtime_params = [param for param in params if type_hints.get(param.name) is ToolRuntimeContext]
        if len(runtime_params) > 1:
            raise MalformedSchemaError(f"Tool '{self.name}' declares more than one ToolRuntimeContext parameter")
        if runtime_params:
            runtime_param = runtime_params[0]
            if runtime_param.kind is not inspect.Parameter.KEYWORD_ONLY:
                raise MalformedSchemaError(f"Tool '{self.name}' ToolRuntimeContext parameter must be keyword-only")
            if runtime_param.default is not inspect.Parameter.empty:
                raise MalformedSchemaError(f"Tool '{self.name}' ToolRuntimeContext parameter may not declare a default")
            self._runtime_param_name = runtime_param.name

        legacy_params = sorted(STRICT_TOOL_RUNTIME_PARAM_NAMES & set(self._param_names))
        if legacy_params:
            raise MalformedSchemaError(
                f"Tool '{self.name}' declares legacy hidden runtime parameters: {', '.join(legacy_params)}. "
                "Use one required keyword-only ToolRuntimeContext parameter."
            )
        if "runtime" in self._param_names and self._runtime_param_name is None:
            raise MalformedSchemaError(
                f"Tool '{self.name}' parameter 'runtime' must be annotated as ToolRuntimeContext"
            )

        self._has_public_params = any(
            self._is_public_param_name(param.name) and param.name != self._runtime_param_name for param in params
        )
        self._has_params = bool(self._param_names)
        for param_name in self._param_names:
            if param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
                raise _reserved_param_error(self.name, param_name)

    def _generate_schema(self) -> type | None:
        """Generate parameter schema from function signature."""
        if not self.func:
            return None

        try:
            return create_model_from_signature(
                func=self.func,
                func_name=self.name,
                param_descriptions=self.param_descriptions,
                exclude_parameters=RESERVED_TOOL_EXECUTION_PARAM_NAMES
                | ({self._runtime_param_name} if self._runtime_param_name is not None else set()),
            )
        except (ValueError, TypeError, RuntimeError) as e:
            raise MalformedSchemaError(f"Failed to generate schema for tool '{self.name}': {e}") from e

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
            logger.debug(f"Failed to infer content type for tool '{self.name}': {redact_text(str(e), max_chars=500)}")
            return None

    def validate_parameters(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        Validate tool parameters against the tool's parameter model.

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
        except ToolValidationError as validation_error:
            safe_increment("tool.parameter_validation_failed", tags=[f"tool:{self.name}"])
            logger.warning(
                f"Parameter validation failed for tool '{self.name}'",
                event="tool.parameter_validation_failed",
                data={
                    "tool_name": self.name,
                    "provided_args": redact_value(args),
                    "error_message": redact_text(str(validation_error)),
                },
            )
            raise

    def validate_argument_value(self, name: str, value: Any) -> Any:
        """``value`` as plain JSON data once argument ``name``'s own type accepts it.

        Raises:
            ValueError: The tool has no such argument, or its type refuses ``value``.
        """
        field = self.args_schema.model_fields.get(name) if self.args_schema is not None else None
        if field is None:
            raise ValueError(f"tool '{self.name}' has no argument '{name}'")
        adapter = TypeAdapter(Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation)
        try:
            return adapter.dump_python(adapter.validate_python(value), mode="json")
        except PydanticValidationError as exc:
            raise ValueError("; ".join(error["msg"] for error in exc.errors())) from exc

    @cached_property
    def parameter_type_hints(self) -> dict[str, str]:
        """Path-keyed, display-oriented labels for public parameter annotations."""
        return build_parameter_type_hints(self.args_schema)

    @cached_property
    def _openai_parameters_schema(self) -> dict[str, Any]:
        """Single source of truth for OpenAI parameter schema (cached)."""
        if not self.args_schema:
            if self._has_public_params:
                raise MalformedSchemaError(
                    f"Tool '{self.name}' declares public parameters but has no parameter schema",
                    details={"tool_name": self.name, "parameters": self._param_names},
                )
            base_schema: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        else:
            try:
                base_schema = get_parameter_schema_clean(self.args_schema, tool_name=self.name)
            except (ValueError, TypeError, RuntimeError) as e:
                raise MalformedSchemaError(f"Failed to generate schema for tool '{self.name}': {e}") from e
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
                        "default": self.async_execution == "worker",
                    },
                )
            else:
                properties.pop("blocking", None)
        required = base_schema.get("required")
        if isinstance(required, list):
            base_schema["required"] = [r for r in required if r != "blocking"]
        return compact_tool_schema(base_schema)

    @cached_property
    def _locked_parameter_schemas(self) -> dict[frozenset[str], dict[str, Any]]:
        return {}

    def parameters_schema_without(self, argument_names: frozenset[str]) -> dict[str, Any]:
        """The OpenAI parameter schema with ``argument_names`` left out, built once per name set.

        The shared cached schema is never mutated; a variant rebuilds only ``properties`` and ``required``.
        """
        variant = self._locked_parameter_schemas.get(argument_names)
        if variant is None:
            schema = self._openai_parameters_schema
            variant = {
                **schema,
                "properties": {
                    name: definition for name, definition in schema["properties"].items() if name not in argument_names
                },
            }
            if isinstance(schema.get("required"), list):
                variant["required"] = [name for name in schema["required"] if name not in argument_names]
            self._locked_parameter_schemas[argument_names] = variant
        return variant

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
        *,
        runtime: ToolRuntimeContext,
        **kwargs,
    ) -> AsyncGenerator[Event, None]:
        """
        Execute tool with enhanced metadata including content_type and icon_color.

        Overrides the base Executable.run() method to provide enhanced metadata
        that includes inferred content_type and explicit icon_color.
        """
        retired_params = sorted(RETIRED_TOOL_RUN_CONTEXT_PARAMS & kwargs.keys())
        if retired_params:
            raise TypeError(
                f"Tool.run() does not accept agent runtime fields: {', '.join(retired_params)}. "
                "Use ToolRuntimeContext for tool runtime capabilities; LLM-using tools own their model configuration."
            )
        if not isinstance(runtime, ToolRuntimeContext):
            raise TypeError("Tool.run requires runtime=ToolRuntimeContext")
        if self.async_execution == "native":
            arguments = parse_tool_input_to_args(tool_name=self.name, raw_input=input)
            blocking = arguments.get("blocking", False)
            if type(blocking) is not bool:
                raise ValueError("blocking must be a boolean")
            runtime = replace(runtime, execution=replace(runtime.execution, blocking=blocking))

        await verify_eval_attempt(EvalEnvironmentAttemptPhase.TOOL)

        require_tool_runtime_enabled(self.name, call_id=runtime.execution.call_id)
        require_chat_only_tool_allowed(self.name, self.source, call_id=runtime.execution.call_id)
        supplied_execution_coordinates = {
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
        }
        for field_name, supplied in supplied_execution_coordinates.items():
            runtime_value = getattr(runtime.execution, field_name)
            if supplied is not None and supplied != runtime_value:
                raise ValueError(
                    f"Tool {self.name!r} received conflicting {field_name}: "
                    "the explicit argument must match ToolRuntimeContext"
                )
        call_id = runtime.execution.call_id
        parent_call_id = runtime.execution.parent_call_id
        root_call_id = runtime.execution.root_call_id
        for field_name, supplied in {
            "conversation_id": conversation_id,
            "message_id": message_id,
        }.items():
            runtime_value = getattr(runtime.conversation, field_name)
            if supplied is not None and supplied != runtime_value:
                raise ValueError(
                    f"Tool {self.name!r} received conflicting {field_name}: "
                    "the explicit argument must match ToolRuntimeContext"
                )
        conversation_id = runtime.conversation.conversation_id
        message_id = runtime.conversation.message_id
        supplied_cancellation_token = kwargs.get("cancellation_token")
        if (
            supplied_cancellation_token is not None
            and runtime.cancellation_token is not None
            and supplied_cancellation_token is not runtime.cancellation_token
        ):
            raise ValueError(f"Tool {self.name!r} received conflicting cancellation_token values")
        if runtime.cancellation_token is not None:
            kwargs["cancellation_token"] = runtime.cancellation_token

        # Bind ContextVars only for sync prep. Do not hold tokens across the
        # async generator / approval wait — that surfaces
        # "Token was created in a different Context" on cleanup.
        override = kwargs.get("approval_config_override", _UNSET)
        with tool_runtime_scope(runtime):
            artifact_scope = current_artifact_authoring_scope()
            private_artifact_output = artifact_scope is not None and artifact_scope.delegated
            effective_config = self._effective_approval_config(override)
            needs_approval = bool(effective_config and effective_config.enabled)
            blocks_noninteractive_prompt = (
                self.name != "ask_question" and self.show_prompt_to_user and not is_interactive_client()
            )
            if blocks_noninteractive_prompt:
                raise _noninteractive_prompt_tool_error(
                    tool_name=self.name,
                    call_id=call_id,
                )

            if metadata is None:
                additional: dict[str, Any] = {}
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
                    source_type=self.timeline_source,
                    additional_data=additional,
                )

        if "filled_arguments" not in kwargs:
            with tool_runtime_scope(runtime):
                kwargs["filled_arguments"] = await self._resolve_filled_arguments(input, kwargs.get("locked_arguments"))
        filled_input = self._input_with_filled_arguments(input, kwargs["filled_arguments"])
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
            runtime=runtime,
            **kwargs,
        ):
            if event.call_id == call_id or event.call_id.startswith(f"{call_id}:phase:"):
                event = replace(event, _withhold_artifact_snapshots=private_artifact_output)
            if event.type == EventType.START and event.call_id == call_id and filled_input is not None:
                event = replace(event, content={**cast(dict[str, Any], event.content), "input": filled_input})
            yield event

    async def _resolve_filled_arguments(
        self, input: str | dict[str, Any], locked_arguments: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """The values the framework fills into this call; none for input that does not parse, which is refused."""
        try:
            supplied = parse_tool_input_to_args(tool_name=self.name, raw_input=input)
        except ToolValidationError:
            return {}
        return await framework_filled_arguments(self, supplied, locked_arguments or {})

    def _input_with_filled_arguments(
        self, input: str | dict[str, Any], filled_arguments: Mapping[str, Any]
    ) -> str | dict[str, Any] | None:
        """The call's input as a person reads it on the START event: the supplied arguments plus the values the
        framework filled in, in the supplied input's own form. ``None`` when nothing was filled in."""
        if not filled_arguments:
            return None
        shown = {**parse_tool_input_to_args(tool_name=self.name, raw_input=input), **filled_arguments}
        return json.dumps(shown, ensure_ascii=False) if isinstance(input, str) else shown

    @property
    def id(self) -> str:
        """Get the unique identifier for this tool."""
        return self._id

    def with_catalog_id(self, tool_id: str) -> "Tool":
        """Keep an agent's catalog identity stable when another tenant syncs the shared definition."""
        tool = copy.copy(self)
        tool.bind_catalog_id(tool_id)
        return tool

    def bind_catalog_id(self, tool_id: str) -> None:
        """Adopt this tool's identity from the tool catalog.

        A code-defined tool mints a process-local UUID at import, which is a
        different value in every process and on every instantiation. Scoped
        resource bindings reference the catalog row, so a tool that keeps its
        generated id can never be matched by one: the override resolves and
        travels in the signed session, then silently fails to apply.

        Binding is by catalog id rather than by name because a name is a label,
        not an identity - it can be reused or changed without the binding
        following it.
        """

        if not tool_id:
            raise ValueError("catalog tool id must be a non-empty string")
        self._id = str(tool_id)

    @property
    def role(self) -> ExecutionType:
        """Execution role for this callable. ``Tool`` instances are always TOOL."""
        return ExecutionType.TOOL

    _eval_environment_arguments = _execution._eval_environment_arguments
    _is_eval_environment_mock = _execution._is_eval_environment_mock
    _execute_with_retry = _execution._execute_with_retry
    _execute_live = _execution._execute_live
    _execution_error = _execution._execution_error
    _effective_execution_timeout = _execution._effective_execution_timeout
    _execute_securely = _execution._execute_securely
    _observe_custom_secure_tool_execution = _execution._observe_custom_secure_tool_execution
    _declared_call_arguments = _execution._declared_call_arguments
    _bind_connections = _execution._bind_connections
    _execute_function_directly = _execution._execute_function_directly
    _initialize_client_dependencies = _execution._initialize_client_dependencies
    _drive_with_progress_emission = _execution._drive_with_progress_emission
    _tool_work_event_stream = _execution._tool_work_event_stream

    @property
    def returns_external_content(self) -> bool:
        """Whether every result comes from code or a service outside AgentFlow (a sandboxed toolkit here), so it
        marks the conversation as having read untrusted content even without a ``content_trust`` label."""
        return self.sandbox_mode == "sugarbun"

    def untrusted_result_label(self, result: Any) -> str | None:
        """The content-trust label that makes this result untrusted content, or ``None``."""
        label = untrusted_content_label(result)
        if label is None and self.returns_external_content:
            return UNTRUSTED_EXTERNAL
        return label

    def requires_approval(self) -> bool:
        """Check if this tool requires approval."""
        return self.approval_config is not None and self.approval_config.enabled

    def _parse_and_validate_input(
        self,
        input: str | dict[str, Any],
        *,
        runtime: ToolRuntimeContext,
        locked_arguments: Mapping[str, Any] | None = None,
        filled_arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Parse input, refuse a supplied locked argument, fill in the framework's values, and validate.

        Every caller that runs a tool (the model, an approver's edit, a direct run, an artifact action and a
        background job) reaches this one entry point. ``filled_arguments`` is :func:`framework_filled_arguments`
        for this call: the fixed values, bound-value labels and resolved defaults. A bound argument takes the value
        ``runtime`` resolves, never its recorded label.
        """
        args = dict(
            parse_tool_input_to_args(
                tool_name=self.name,
                raw_input=input,
            )
        )
        for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
            args.pop(param_name, None)
        locked = locked_arguments or {}
        if filled_arguments:
            bound = {name for name, value in locked.items() if isinstance(value, SystemValueBinding)}
            filled = {name: value for name, value in filled_arguments.items() if name not in bound}
        else:
            filled = {}
        if locked:
            args = apply_locked_arguments(self.name, args, locked, runtime=runtime)
        if filled:
            args = {**args, **filled}

        if self.args_schema is not None:
            validated_args = self.validate_parameters(args)
            logger.debug(f"Tool '{self.name}' parameters validated successfully")
            return validated_args

        if self._has_public_params:
            return self.validate_parameters(args)

        if self.func and self._has_params:
            return {}

        return args

    def _effective_approval_config(
        self,
        approval_config_override: "ApprovalConfig | None | _Sentinel" = _UNSET,
    ) -> ApprovalConfig | None:
        effective_config: ApprovalConfig | None = (
            self.approval_config if isinstance(approval_config_override, _Sentinel) else approval_config_override
        )
        return apply_tool_approval_policy(
            self.name,
            effective_config,
            policy=get_tool_approval_policy(self.name),
            declared_approval_config=self.approval_config,
        )

    async def _handle_approval_workflow(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime: ToolRuntimeContext,
        approval_config_override: "ApprovalConfig | None | _Sentinel" = _UNSET,
        on_approved: "Callable[[], Awaitable[None]] | None" = None,
        approval_preview: dict[str, Any] | None = None,
        approval_required: bool = False,
        approval_server_evidence: dict[str, Any] | None = None,
        execution_safety: dict[str, Any] | None = None,
        locked_arguments: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
        """Handle approval request/response cycle if configured.

        Approval waiting runs outside ``tool_runtime_scope``. ContextVar tokens
        must not span suspend/resume across approval waits. Approval identity
        comes from ``runtime`` / ``context``.

        Args:
            approval_config_override: Per-agent approval config from the
                agent_tools junction table. When provided (including None),
                it takes priority over self.approval_config.
            on_approved: Optional post-approval execution-permission recheck; raising from
                it aborts execution through the standard tool-error path.
            approval_preview: JSON object from ``pre_approval_check`` for the approval card.
            approval_required: ``pre_approval_check`` returned ``RequiredApproval``: this call waits for the
                user even when the tool, a request policy or an agent override has approval off.
            execution_safety: The execution-safety confirmation this call needs (a write or egress after untrusted
                content), shown on the approval card; ``approval_required`` is set with it.
            locked_arguments: The workspace's locked arguments. ``validated_args`` already carries them; an
                approver's edit states only the unlocked arguments and is refused when it names a locked one.
        """
        # Resolve policy under a short same-Context bind (request-cache policies).
        with tool_runtime_scope(runtime):
            effective_config = self._effective_approval_config(approval_config_override)
            run_policy = get_tool_approval_policy(self.name)
        declared = self.approval_config
        if runtime.client.automated:
            if run_policy == "never":
                # Nobody watches an automated run: a saved 'never' policy waives no approval, whether the
                # tool declares it or the agent's tool config or tenant catalog sets it.
                effective_config = (
                    declared if isinstance(approval_config_override, _Sentinel) else approval_config_override
                )
            if (
                declared is not None
                and declared.enabled
                and declared.policy_overridable
                and self.name in runtime.client.owner_pre_authorized_tools
            ):
                # The automation's owner pre-authorized this tool for unattended runs (recorded grant, A13):
                # the only waiver in an automated run.
                effective_config = None
        if approval_required and not (effective_config and effective_config.enabled):
            effective_config = (self.approval_config or ApprovalConfig()).model_copy(update={"enabled": True})

        claim = job_claim.current_job_claim()
        if claim is not None and claim.approval_wait_id and claim.approval_wait_call_id == context.call_id:
            effective_config = await approval_policy_for_dispatch(claim.job_id, claim.approval_wait_id, context.call_id)
        if not (effective_config and effective_config.enabled):
            return

        locked = locked_arguments or {}
        shown_locked = shown_locked_arguments(locked)

        def _validate_modified_arguments(modified_arguments: dict[str, Any]) -> dict[str, Any]:

            # Approver edits are user-authored, not model-admitted evidence.
            expand_citation_arguments(modified_arguments, None)
            # The card shows each locked argument as it is shown everywhere (a fixed value, a bound value's label);
            # an edit that sends it back unchanged is not an attempt to set it.
            edited = {
                name: value
                for name, value in modified_arguments.items()
                if not (name in shown_locked and json_values_equal(value, shown_locked[name]))
            }
            approved = self._parse_and_validate_input(edited, runtime=runtime, locked_arguments=locked)
            validated_args.clear()
            validated_args.update(approved)
            return {**approved, **shown_locked}

        async for event in handle_executable_approval_workflow(
            tool_id=self.id,
            tool_name=self.name,
            arguments={**validated_args, **shown_locked},
            description=self.description,
            approval_config=effective_config,
            context=context,
            agent_name=None,
            interactive=runtime.client.interactive,
            display_metadata=self.get_display_metadata(),
            validate_modified_arguments=_validate_modified_arguments,
            on_approved=on_approved,
            approval_preview=approval_preview,
            approval_server_evidence=approval_server_evidence,
            arguments_editable=self.pre_approval_check is None,
            execution_safety=execution_safety,
            unattended=runtime.client.automated,
        ):
            yield event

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
            terminal_result_seen = False
            saw_live_output = False
            result_iterator: AsyncIterator[Any] = result.__aiter__()

            def _mark_terminal_result() -> None:
                nonlocal terminal_result_seen
                if terminal_result_seen:
                    raise ToolExecutionError(
                        message=(
                            f"Tool '{self.name}' streamed multiple non-live terminal results. "
                            "Yield live ToolProgress/ToolResultDelta chunks while running, then one final result."
                        ),
                        tool_name=self.name,
                        inputs={},
                        execution_id=context.call_id,
                        is_retryable=False,
                        error_type="MULTIPLE_TERMINAL_RESULTS",
                    )
                terminal_result_seen = True

            try:
                while True:
                    await ensure_owned_seq_capacity(context)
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
                        if chunk_type in USER_INTERACTION_EVENT_TYPES:
                            # User-interaction tools (for example ask_question) have their own
                            # request-level timeout semantics and should not be pre-empted by the
                            # generic tool async-generator timeout while waiting for user input.
                            if chunk.starts_user_interaction_wait and interaction_timeout_pause_started_at is None:
                                interaction_timeout_pause_started_at = time.monotonic()
                            elif (
                                chunk_type in USER_INTERACTION_WAIT_TERMINAL_EVENTS
                                and interaction_timeout_pause_started_at is not None
                            ):
                                deadline += time.monotonic() - interaction_timeout_pause_started_at
                                interaction_timeout_pause_started_at = None

                        is_own_end_event = chunk_type == EventType.END and chunk.call_id == context.call_id
                        if is_own_end_event and isinstance(chunk.content, dict) and "result" in chunk.content:
                            _mark_terminal_result()
                            terminal_result_from_events = chunk.content.get("result")
                        if is_own_end_event:
                            # The wrapped Executable owns the public lifecycle
                            # END. Treat generator END chunks as result signals
                            # so clients never see an END followed by more tool
                            # output and then another END from Executable.run().
                            continue

                        normalized_event, is_terminal_delta, saw_live_output = self._normalize_stream_event(
                            context=context,
                            chunk_type=chunk_type,
                            mark_terminal_result=_mark_terminal_result,
                            chunk=chunk,
                            saw_live_output=saw_live_output,
                        )
                        await self._persist_live_output_delta(normalized_event, context)
                        yield normalized_event
                        if is_terminal_delta:
                            emitted_result_delta = True
                    else:
                        event, saw_live_output, emitted_result_delta = self._normalize_raw_result(
                            context=context,
                            mark_terminal_result=_mark_terminal_result,
                            chunk=chunk,
                            saw_live_output=saw_live_output,
                            emitted_result_delta=emitted_result_delta,
                        )
                        if event is None:
                            continue
                        await self._persist_live_output_delta(event, context)
                        yield event

                self._require_terminal_result(
                    saw_live_output=saw_live_output, terminal_result_seen=terminal_result_seen, context=context
                )

                if not emitted_result_delta and terminal_result_seen:
                    event = Event.delta(
                        call_id=context.call_id,
                        content=self._terminal_result_to_jsonable(terminal_result_from_events, context),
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
                content=self._terminal_result_to_jsonable(result, context),
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

    def _normalize_stream_event(
        self,
        *,
        context: ExecutionContext,
        chunk_type: EventType,
        mark_terminal_result: Callable[[], None],
        chunk: Event,
        saw_live_output: bool,
    ) -> tuple[Event, bool, bool]:
        # Forward tool-emitted Event chunks as first-class events.
        # Normalize sequencing and context linkage so downstream timeline
        # consumers can order and render them consistently.
        normalized_parent_call_id = chunk.parent_call_id if chunk.parent_call_id is not None else context.parent_call_id
        normalized_metadata = chunk.metadata or context.metadata
        chunk = replace(chunk, content=child_scope_live_payload(chunk.content))
        live_content_type = validate_live_stream_content_type(chunk.content)
        if chunk_type == EventType.DELTA and live_content_type:
            saw_live_output = True
            normalized_metadata = (normalized_metadata or EventMetadata()).with_live_output(live_content_type)
        is_terminal_delta = (
            chunk_type == EventType.DELTA
            and chunk.call_id == context.call_id
            and chunk.content is not None
            and not live_content_type
        )
        if is_terminal_delta:
            mark_terminal_result()
        normalized_seq = chunk.seq if chunk.seq is not None else context.next_seq()
        normalized_event = replace(
            chunk,
            content=(
                self._terminal_result_to_jsonable(chunk.content, context)
                if is_terminal_delta
                else _bounded_live_payload_to_jsonable(chunk.content, live_content_type)
            ),
            parent_call_id=normalized_parent_call_id,
            root_call_id=context.root_call_id,
            metadata=normalized_metadata,
            seq=normalized_seq,
        )
        return normalized_event, is_terminal_delta, saw_live_output

    def _normalize_raw_result(
        self,
        *,
        context: ExecutionContext,
        mark_terminal_result: Callable[[], None],
        chunk: Any,
        saw_live_output: bool,
        emitted_result_delta: bool,
    ) -> tuple[Event | None, bool, bool]:
        # Otherwise, wrap raw content in Event.delta
        chunk = child_scope_live_payload(chunk)
        live_content_type = validate_live_stream_content_type(chunk)
        normalized_chunk = (
            _bounded_live_payload_to_jsonable(chunk, live_content_type)
            if live_content_type
            else self._terminal_result_to_jsonable(chunk, context)
        )
        if normalized_chunk is None:
            return None, saw_live_output, emitted_result_delta
        if live_content_type:
            saw_live_output = True
        event_metadata = (
            (context.metadata or EventMetadata()).with_live_output(live_content_type)
            if live_content_type
            else context.metadata
        )
        if not live_content_type:
            mark_terminal_result()
            emitted_result_delta = True
        event = Event.delta(
            call_id=context.call_id,
            content=normalized_chunk,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=event_metadata,
            seq=context.next_seq(),
        )
        return event, saw_live_output, emitted_result_delta

    def _require_terminal_result(
        self, *, saw_live_output: bool, terminal_result_seen: bool, context: ExecutionContext
    ) -> None:
        if saw_live_output and not terminal_result_seen:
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

    def _terminal_result_to_jsonable(self, value: Any, context: ExecutionContext) -> Any:
        """JSON form of this tool's result; a declared dataset passes the dataset boundary first.

        A dataset's numeric ``Decimal`` values become JSON numbers here, before the generic
        serializer would turn them into strings, and a result that breaks its declared dataset
        contract fails the call instead of reaching the cache, the model or a view.
        """

        declaration = dataset_declaration(self.name)
        if declaration is not None:
            try:
                value = canonical_dataset_result(
                    value, items_key=declaration.items_key, columns_key=declaration.columns_key
                )
            except DatasetContractError as exc:
                raise ToolExecutionError(
                    message=f"{self.name} returned a result that violates its declared dataset schema: {exc}",
                    tool_name=self.name,
                    inputs={},
                    execution_id=context.call_id,
                    is_retryable=False,
                    error_type="DatasetContractError",
                ) from exc
        return bounded_tool_result_to_jsonable(value)

    async def _mark_untrusted_result(
        self, event: Event, context: ExecutionContext, runtime: ToolRuntimeContext
    ) -> None:
        """Mark the conversation before an untrusted terminal result of this call reaches the model."""
        conversation_id = runtime.conversation.conversation_id
        if event.type != EventType.DELTA or event.call_id != context.call_id or conversation_id is None:
            return
        if validate_live_stream_content_type(event.content):
            return
        # A large result reaches here as its bounded preview; its label is read from the complete result.
        result = (
            event.content._unbounded_tool_result
            if isinstance(event.content, _ClientBoundedToolResult)
            else event.content
        )
        label = self.untrusted_result_label(result)
        if label is not None:
            await record_untrusted_content(
                conversation_id=conversation_id, tool_name=self.name, content_trust=label, call_id=context.call_id
            )

    async def _persist_live_output_delta(self, event: Event, context: ExecutionContext) -> None:
        if event.type != EventType.DELTA or event.call_id != context.call_id:
            return
        if not context.conversation_id or not context.call_id:
            return

        output_data = safe_json_serialize(event.content)
        if not isinstance(output_data, dict):
            return
        live_content_type = validate_live_stream_content_type(output_data)
        if not live_content_type:
            return

        await persist_live_stream_delta(
            output_data,
            content_type=live_content_type,
            call_id=context.call_id,
            conversation_id=context.conversation_id,
            tool_name=self.name,
        )

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncGenerator[Event, None]:
        """Run one call; a tool error leaves carrying each bound system value's label, never its value, and a refused
        model the workspace fixed is reported to the admin who can change it."""
        locked_arguments = kwargs.get("locked_arguments")
        runtime = kwargs.get("runtime")
        try:
            async with contextlib.aclosing(self._do_call(input, context, **kwargs)) as events:
                async for event in events:
                    yield event
        except ToolError as exc:
            if isinstance(runtime, ToolRuntimeContext):
                action = await best_effort_integration_action(exc, runtime=runtime)
                if action is not None:
                    exc.details["integration_action"] = action
                    yield Event(
                        EventType.INTEGRATION_ACTION,
                        call_id=context.call_id,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        content=action,
                        seq=context.next_seq(),
                    )
            if locked_arguments:
                address_locked_argument_refusal(exc, locked_arguments)
            if locked_arguments and isinstance(runtime, ToolRuntimeContext):
                conceal_bound_values(exc, locked_arguments, runtime)
            raise

    async def _do_call(self, input: str, context: ExecutionContext, **kwargs) -> AsyncGenerator[Event, None]:
        """
        Execute the wrapped function using Executable protocol.

        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            **kwargs: Additional parameters

        Yields:
            Event.delta with progress updates and final result
        """
        invocation = _ToolInvocation(tool=self, input=input, context=context, kwargs=kwargs)
        invocation.prepare_runtime()

        def close_phase(
            phase: TracePhase | None,
            *,
            success: bool = True,
            exc: BaseException | None = None,
        ) -> Event | None:
            if phase is None:
                return None
            end_event = phase.end_event(
                context,
                result={"tool_name": self.name},
                success=success,
                error_type=type(exc).__name__ if exc else None,
                error_message=str(exc) if exc else None,
            )
            queue_trace_phase_persistence(context, end_event)
            return end_event

        try:
            if context.persist_trace_phases:
                invocation.prepare_phase = TracePhase.start(
                    context,
                    "prepare_tool_execution",
                    "Prepare tool execution",
                    input_data={"tool_name": self.name},
                )
                yield invocation.prepare_phase.start_event()

            await invocation.prepare_approval()
            approval_terminal_metadata = None
            if not invocation.is_eval_environment_mock:
                async for event in self._handle_approval_workflow(
                    invocation.validated_args,
                    context,
                    invocation.runtime,
                    approval_config_override=invocation.approval_override,
                    on_approved=invocation.on_approved,
                    approval_preview=invocation.approval_preview,
                    approval_required=invocation.approval_required,
                    approval_server_evidence=invocation.approval_server_evidence,
                    execution_safety=invocation.safety_confirmation.to_dict()
                    if invocation.safety_confirmation is not None
                    else None,
                    locked_arguments=invocation.locked_arguments,
                ):
                    yield event
                    if event.type in {EventType.APPROVAL_REQUIRED, EventType.APPROVAL_APPROVED}:
                        invocation.approval_requested = True
                    if event.type == EventType.APPROVAL_APPROVED:
                        if (
                            not isinstance(event.content, dict)
                            or not isinstance(event.content.get("id"), str)
                            or not event.content["id"]
                        ):
                            raise ValueError("Approved tool event requires its persisted approval request ID")
                        invocation.approval_request_id = event.content["id"]
                    invocation.approval_terminal_payload = approval_terminal_payload_from_event(event)
                    if invocation.approval_terminal_payload is not None:
                        approval_terminal_metadata = event.metadata
                        break
                await invocation.apply_approval_outcome()
        except ApprovalDispatchParked:
            prepare_end = close_phase(invocation.prepare_phase)
            if prepare_end is not None:
                yield prepare_end
            raise
        except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
            prepare_end = close_phase(invocation.prepare_phase, success=False, exc=exc)
            if prepare_end is not None and not isinstance(exc, GeneratorExit):
                yield prepare_end
            raise
        prepare_end = close_phase(invocation.prepare_phase)
        if prepare_end is not None:
            yield prepare_end
        if invocation.approval_terminal_payload is not None:
            yield Event.delta(
                call_id=context.call_id,
                content=invocation.approval_terminal_payload,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=(approval_terminal_metadata or context.metadata or EventMetadata()).with_content_type("json"),
                seq=context.next_seq(),
            )
            return

        # 3. Drive the wrapped function after approval (or immediately when no
        # approval). The worker below owns the runtime bind so its ContextVar
        # tokens are set and reset in the same Task.
        # One emitter lifecycle wraps the entire result-consumption path:
        # awaiting ``_execute_with_retry`` (where coroutine tools do their work)
        # AND iterating ``_emit_result_events`` (where async-generator tools
        # actually run). Async-generator tools return the generator object
        # synchronously from ``_execute_with_retry`` and only do work when
        # consumed — so the emitter must stay alive through that consumption,
        # not stop the moment the retry coroutine returns.
        execute_phase = None
        try:
            await verify_eval_attempt(
                EvalEnvironmentAttemptPhase.RESUME
                if invocation.approval_requested
                else EvalEnvironmentAttemptPhase.TOOL
            )
            if context.persist_trace_phases:
                execute_phase = TracePhase.start(
                    context,
                    "execute_tool",
                    "Execute tool",
                    input_data={"tool_name": self.name},
                )
                yield execute_phase.start_event()

            async with contextlib.AsyncExitStack() as execution_stack:
                if invocation.execution_guard is not None and not invocation.is_eval_environment_mock:
                    await execution_stack.enter_async_context(invocation.execution_guard)
                async for event in self._drive_with_progress_emission(
                    invocation.validated_args,
                    context,
                    invocation.runtime,
                    execution_timeout_override=invocation.execution_timeout_override,
                ):
                    if not invocation.is_eval_environment_mock:
                        await self._mark_untrusted_result(event, context, invocation.runtime)
                    yield event
        except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
            execute_end = close_phase(execute_phase, success=False, exc=exc)
            if execute_end is not None and not isinstance(exc, GeneratorExit):
                yield execute_end
            raise
        await invocation.clear_connection_failures()
        execute_end = close_phase(execute_phase)
        if execute_end is not None:
            yield execute_end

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
            "source": self.source,
            "timeline_source": self.timeline_source,
            "show_prompt_to_user": self.show_prompt_to_user,
            "show_in_timeline": self.show_in_timeline,
            "show_in_panel": self.show_in_panel,
            "auth": self.auth,
            "supports_async": self.supports_async,
            "runtime_visibility": self.runtime_visibility,
            "client_dependencies": list(self.client_dependencies),
            "integration_dependencies": integration_dependencies_to_dicts(self.integration_dependencies),
        }


@dataclass(eq=False, repr=False)
class _ToolInvocation:
    """Keep approval evidence and tool runtime state local to a single invocation."""

    tool: Tool
    input: str
    context: ExecutionContext
    kwargs: dict[str, Any]

    def prepare_runtime(self) -> None:
        # 1. Parse and validate input
        self.approval_override = self.kwargs.pop("approval_config_override", _UNSET)
        self.execution_timeout_override = self.kwargs.pop("execution_timeout_override", _UNSET)
        self.locked_arguments = self.kwargs.pop("locked_arguments", None)
        self.filled_arguments = self.kwargs.pop("filled_arguments", None)
        self.on_approved = self.kwargs.pop("on_approved", None)
        self.execution_guard = cast(
            contextlib.AbstractAsyncContextManager[Any] | None, self.kwargs.pop("execution_guard", None)
        )
        self.runtime = self.kwargs.pop("runtime", None)
        if not isinstance(self.runtime, ToolRuntimeContext):
            raise ValueError("Tool.run requires a ToolRuntimeContext")
        # A reused runtime cannot carry an earlier invocation's approval grant.
        # Only this call's verified persisted approval may populate this field.
        self.runtime = replace(
            self.runtime,
            execution=replace(
                self.runtime.execution,
                approved_evidence=None,
                user_approved=False,
                idempotency_key=operation_key(self.runtime),
                operation=self.tool.operation,
            ),
        )
        if self.runtime.cancellation_token is None:
            self.runtime = replace(self.runtime, cancellation_token=self.context.cancellation_token)
        elif self.runtime.cancellation_token is not self.context.cancellation_token:
            raise ValueError(f"Tool {self.tool.name!r} runtime cancellation_token does not match execution context")

        self.prepare_phase: TracePhase | None = None
        self.eval_environment = self.runtime.client.eval_environment

        if recorded_tool_replay_active():
            self.context.recorded_tool_call = take_recorded_tool_call(
                self.tool.name, dict(parse_tool_input_to_args(tool_name=self.tool.name, raw_input=self.input))
            )
        self.is_eval_environment_mock = self.context.recorded_tool_call is not None or (
            find_tool_mock(self.runtime.client.eval_tool_mocks, self.tool) is not None
            or self.tool._is_eval_environment_mock(self.eval_environment)
        )

        if not self.is_eval_environment_mock and blocks_live_tool(self.runtime.client.tool_effects_mode, self.tool):
            raise ToolError(
                f"Isolated mode requires a saved response for {self.tool.name!r}. "
                "Add a mock or explicitly choose live tools.",
                tool_name=self.tool.name,
                is_retryable=False,
                error_type="TOOL_MOCK_REQUIRED",
            )

    async def prepare_approval(self) -> None:
        self.validated_args = self.tool._parse_and_validate_input(
            self.input,
            runtime=self.runtime,
            locked_arguments=self.locked_arguments,
            filled_arguments=self.filled_arguments,
        )

        if self.runtime.client.automated and not self.tool.automated_runs:
            raise ToolError(
                f"{self.tool.name} is not available in automated runs; it can only be used in a chat with the user.",
                tool_name=self.tool.name,
                is_retryable=False,
                error_type="TOOL_UNAVAILABLE_IN_AUTOMATED_RUN",
            )

        enforce_unattended_goal_outbound_policy(
            tool_name=self.tool.name,
            tool_args=self.validated_args,
            goal_mode_active=self.runtime.client.goal_mode_active,
            goal_unattended=self.runtime.client.goal_unattended,
            goal_autonomy_value=self.runtime.client.goal_autonomy,
        )

        # Optional pre-approval gate (e.g. Linear OAuth) and approval preview. Runs under a
        # short runtime bind, then exits before any approval wait.
        self.approval_preview = None
        self.approval_required = False
        self.approval_server_evidence = None
        pre_approval_check = self.tool.pre_approval_check
        if callable(pre_approval_check) and not self.is_eval_environment_mock:
            with tool_runtime_scope(self.runtime):
                if self.eval_environment is not None:
                    with live_tool_scope(self.tool.name):
                        check_result = await pre_approval_check(
                            self.tool._declared_call_arguments(self.validated_args), self.runtime
                        )
                else:
                    check_result = await pre_approval_check(
                        self.tool._declared_call_arguments(self.validated_args), self.runtime
                    )
            if isinstance(check_result, RequiredApproval):
                self.approval_preview, self.approval_required = check_result.preview, True
                self.approval_server_evidence = check_result.server_evidence
            else:
                self.approval_preview = check_result

        # A call that may wait on a card first checks its connections, so a missing one returns the connect
        # prompt instead of an approval the call could never use.
        if self.tool.connection_requirements and not self.is_eval_environment_mock:
            with tool_runtime_scope(self.runtime):
                configured_approval = self.tool._effective_approval_config(self.approval_override)
            if (
                self.approval_required
                or self.tool.operation != "read"
                or (configured_approval is not None and configured_approval.enabled)
            ):
                connections = await self.tool._bind_connections(self.runtime)
                await connections.aclose()

        # Writes and egress after untrusted content wait for the user (see execution_safety).
        self.safety_confirmation = None
        if not self.is_eval_environment_mock:
            self.safety_confirmation = await require_execution_safety(
                tool_name=self.tool.name,
                operation=self.tool.operation,
                targets=self.tool.targets,
                arguments=self.validated_args,
                fixed_arguments=frozenset(self.locked_arguments or {}),
                runtime=self.runtime,
            )
            if self.safety_confirmation is not None:
                self.approval_required = True

        # 2. Handle approval if required (per-agent override takes priority)
        self.approval_terminal_payload: dict[str, Any] | None = None

        self.approval_requested = False
        self.approval_request_id = None

    async def apply_approval_outcome(self) -> None:
        if self.safety_confirmation is not None:
            await record_confirmation_outcome(
                confirmation=self.safety_confirmation,
                outcome=_safety_outcome(self.approval_terminal_payload),
                tool_name=self.tool.name,
                approval_request_id=(
                    self.approval_request_id
                    if self.approval_terminal_payload is None
                    else self.approval_terminal_payload["approval_request_id"]
                ),
                arguments=self.validated_args,
                targets=self.tool.targets,
                runtime=self.runtime,
            )
        if self.approval_requested and self.approval_terminal_payload is None:
            self.runtime = replace(self.runtime, execution=replace(self.runtime.execution, user_approved=True))
            if self.approval_server_evidence is not None:
                approved_request = (
                    await ArtifactService.get_approval_request(self.approval_request_id)
                    if isinstance(self.approval_request_id, str)
                    else None
                )
                evidence = approved_request.server_evidence if approved_request else None
                tool_identity_matches = approved_request is not None and approved_request.tool_id == self.tool.id
                if (
                    not tool_identity_matches
                    and approved_request is not None
                    and approved_request.dispatch_wait_job_id is not None
                ):
                    # Code-defined Tool IDs are process-local. A resumed approval
                    # instead proves its actual current dispatch claim; the checks
                    # below still bind the name, actor, call, arguments and evidence.

                    claim = job_claim.current_job_claim()
                    tool_identity_matches = (
                        claim is not None
                        and claim.approval_wait_id == approved_request.id
                        and await dispatch_wait_queries.dispatch_wait_is_active(approved_request, claim=claim)
                    )
                if (
                    approved_request is None
                    or approved_request.status != ApprovalStatus.APPROVED
                    or not tool_identity_matches
                    or approved_request.tool_name != self.tool.name
                    or approved_request.user_id != self.runtime.identity.user_id
                    or approved_request.conversation_id != self.runtime.conversation.conversation_id
                    or approved_request.call_id != self.context.call_id
                    or not json_values_equal(
                        approved_request.arguments,
                        {**self.validated_args, **shown_locked_arguments(self.locked_arguments or {})},
                    )
                    or evidence is None
                    or evidence.tenant != get_current_tenant()
                    or evidence.actor_id != self.runtime.identity.user_id
                    or evidence.conversation_id != self.runtime.conversation.conversation_id
                    or evidence.call_id != self.context.call_id
                    or evidence.tool_name != self.tool.name
                    or not json_values_equal(
                        evidence.arguments,
                        {**self.validated_args, **shown_locked_arguments(self.locked_arguments or {})},
                    )
                ):
                    raise ToolExecutionError(
                        message="Approved evidence is missing or belongs to a different invocation. "
                        "Request a new preview and approval before retrying.",
                        tool_name=self.tool.name,
                        inputs=redact_value(self.validated_args),
                        execution_id=self.context.call_id,
                        is_retryable=False,
                        error_type="APPROVAL_EVIDENCE_INVALID",
                    )
                self.runtime = replace(
                    self.runtime, execution=replace(self.runtime.execution, approved_evidence=evidence)
                )

    async def clear_connection_failures(self) -> None:
        if not self.is_eval_environment_mock and self.tool.connection_requirements:
            await clear_integration_transport_failures(
                user_id=self.runtime.identity.user_id,
                agent_id=self.runtime.identity.agent_id,
                entry_ids=[
                    f"connection:{requirement.provider}"
                    for requirement in self.tool.connection_requirements
                    if requirement.owner == "user" and requirement.provider is not None
                ],
            )
