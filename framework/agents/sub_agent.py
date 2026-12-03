"""
SubAgent: a full Agent that exposes a tool-calling schema so parent agents
can delegate to it. Has its own tools, its own prompt, its own memory scope.
The parent invokes via ``message`` (natural language) — business arguments
belong inside the sub-agent's own tool calls, not on the delegation
interface. Set ``blocking=False`` at the call site to run in the background
(result routes back through the batch processor + outbox).

Inherits Agent's ``run()`` / ``_do()`` loop; differs by:
- ``role = ExecutionType.SUB_AGENT`` (dispatch discriminator)
- tool-call ``args_schema`` (handoff payload plus model/reasoning-effort/blocking/response-shaping controls)
- ``execute_as_tool()`` adapter that unpacks those fields and calls ``run()``
- ``parent_agent_id`` for multi-agent attribution
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
import contextlib
import copy
import dataclasses
from datetime import datetime
from enum import Enum
from functools import cached_property, lru_cache
import json
from typing import Annotated, Any, ClassVar, TypeAlias, cast
import uuid

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model, model_validator
from pydantic_core import PydanticCustomError

from framework.agents.agent import Agent
from framework.artifacts.defaults import ProgressPhrase
from framework.context.tool_context import get_personalization, set_personalization
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.llm.model_registry import JsonSchemaModelArgument, ReasoningEffortValue, normalize_supported_model_id
from framework.llm.reasoning import ReasoningConfig
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig
from framework.models.enums import ExecutionType
from framework.models.executable import Event, ExecutionContext, ensure_owned_seq_capacity, progress_delta_event
from framework.personalization import (
    STYLE_OPTIONS,
    VERBOSITY_OPTIONS,
    VOICE_OPTIONS,
    validate_style,
    validate_verbosity,
    validate_voice,
)
from framework.tools.clean_validation import compact_tool_schema, get_parameter_schema_clean
from framework.tools.progress import DeclarativeProgressEmitter
from framework.utils.kwargs_utils import build_call_id
from framework.utils.serialization import safe_json_loads

logger = get_logger()

# Controls only calling code sets, as ``execute_as_tool`` keyword arguments. They are not tool-call arguments:
# the tool schema does not declare them and refuses a call or an approval edit that supplies one. ``reasoning`` is
# the structured intent the framework derives from the ``reasoning_effort`` argument.
_CALLER_ONLY_CONTROL_FIELD_NAMES = frozenset({"temperature", "reasoning", "include_reasoning"})
# The tool-call arguments a workspace admin may fix on a sub-agent.
SUB_AGENT_LOCKABLE_ARGUMENT_NAMES = frozenset({"model", "reasoning_effort"})


_OptionalModelArgument: TypeAlias = JsonSchemaModelArgument | None


def _string_option_enum(name: str, options: dict[str, tuple[str, str]]) -> Any:
    return Enum(name, {option.replace("-", "_"): option for option in options}, type=str)


_VOICE_OPTION_TYPE = _string_option_enum("SubAgentVoiceOption", VOICE_OPTIONS)
_STYLE_OPTION_TYPE = _string_option_enum("SubAgentStyleOption", STYLE_OPTIONS)
_VERBOSITY_OPTION_TYPE = _string_option_enum("SubAgentVerbosityOption", VERBOSITY_OPTIONS)


def _sub_agent_control_fields() -> dict[str, tuple[Any, Any]]:
    """The controls a sub-agent tool call accepts as arguments."""
    return {
        "model": (
            _OptionalModelArgument,
            Field(
                default=None,
                description=(
                    "Chat model id to run this sub-agent on. Omit it to use the sub-agent's default model; set it "
                    "only when the task clearly calls for a different model. Call list_models to see the models "
                    "you can choose."
                ),
            ),
        ),
        "reasoning_effort": (
            ReasoningEffortValue | None,
            Field(
                default=None,
                description=(
                    "Reasoning effort for this run; 'none' turns reasoning off. Omit it to use the sub-agent's "
                    "default; set it only when the task clearly calls for deeper or lighter reasoning. list_models "
                    "shows the efforts each model supports."
                ),
            ),
        ),
        "voice": (
            _VOICE_OPTION_TYPE | None,
            Field(
                default=None,
                description="Voice override.",
            ),
        ),
        "style": (
            _STYLE_OPTION_TYPE | None,
            Field(
                default=None,
                description="Structure override.",
            ),
        ),
        "verbosity": (
            _VERBOSITY_OPTION_TYPE | None,
            Field(
                default=None,
                description="Detail level override.",
            ),
        ),
        "blocking": (
            bool,
            Field(
                default=True,
                description="Wait for the result; false runs in background.",
            ),
        ),
    }


_SUB_AGENT_CONTROL_FIELD_NAMES = _CALLER_ONLY_CONTROL_FIELD_NAMES | frozenset(_sub_agent_control_fields())


def _refuse_caller_only_arguments(caller_only_field_names: frozenset[str]) -> Any:
    """A before-validator that refuses tool-call arguments naming a caller-only control."""

    def refuse(_cls: type[BaseModel], arguments: Any) -> Any:
        if not isinstance(arguments, dict):
            return arguments
        supplied = sorted(caller_only_field_names.intersection(arguments))
        if supplied:
            raise PydanticCustomError(
                "sub_agent_caller_only_argument",
                "This sub-agent does not accept {names}: {subject} set by the run that calls it, not by "
                "tool-call arguments. Call it again without {pronoun}.",
                {
                    "names": ", ".join(f"'{name}'" for name in supplied),
                    "subject": "it is" if len(supplied) == 1 else "they are",
                    "pronoun": "it" if len(supplied) == 1 else "them",
                },
            )
        return arguments

    return model_validator(mode="before")(classmethod(refuse))


def _control_field_names(implementation: type["SubAgent"]) -> frozenset[str]:
    custom_input_model = implementation._sub_agent_definition.input_model
    if custom_input_model is None:
        return _SUB_AGENT_CONTROL_FIELD_NAMES
    return frozenset(name for name in _SUB_AGENT_CONTROL_FIELD_NAMES if name not in custom_input_model.model_fields)


def _args_schema(implementation: type["SubAgent"], name: str) -> type[BaseModel]:
    custom_input_model = implementation._sub_agent_definition.input_model
    model_factory = cast(Any, create_model)
    if custom_input_model is not None:
        control_field_names = _control_field_names(implementation)
        control_fields = {
            field_name: field
            for field_name, field in _sub_agent_control_fields().items()
            if field_name in control_field_names
        }
        caller_only_field_names = _CALLER_ONLY_CONTROL_FIELD_NAMES & control_field_names
        if not control_fields and not caller_only_field_names:
            return custom_input_model
        return cast(
            type[BaseModel],
            model_factory(
                f"{custom_input_model.__name__}WithSubAgentControls",
                __base__=custom_input_model,
                __validators__={"refuse_caller_only_arguments": _refuse_caller_only_arguments(caller_only_field_names)},
                **control_fields,
            ),
        )

    schema_model_name = f"{name.replace(' ', '_')}ToolInputModel"
    fields = {
        "message": (
            str,
            Field(
                ...,
                description=(
                    "The user's request with its meaning unchanged and no added constraints, plus the context "
                    "and the fields or evidence to return."
                ),
            ),
        ),
        **_sub_agent_control_fields(),
    }
    return cast(
        type[BaseModel],
        model_factory(
            schema_model_name,
            __config__=ConfigDict(extra="forbid"),
            __validators__={
                "refuse_caller_only_arguments": _refuse_caller_only_arguments(_CALLER_ONLY_CONTROL_FIELD_NAMES)
            },
            **fields,
        ),
    )


def _input_schema_openai(implementation: type["SubAgent"], name: str) -> dict[str, Any]:
    return compact_tool_schema(get_parameter_schema_clean(_args_schema(implementation, name)))


def _tool_definition(name: str, description: str | None, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description or f"Sub-agent: {name}",
            "parameters": parameters,
        },
    }


@lru_cache(maxsize=512)
def _catalog_input_schema_openai(implementation: type["SubAgent"]) -> dict[str, Any]:
    # Agent names only label the generated model; cleaned parameters belong to its implementation.
    return _input_schema_openai(implementation, implementation.__name__)


@lru_cache(maxsize=512)
def _catalog_parameters_schema_without(
    implementation: type["SubAgent"], argument_names: frozenset[str]
) -> dict[str, Any]:
    schema = _catalog_input_schema_openai(implementation)
    variant = {
        **schema,
        "properties": {name: field for name, field in schema["properties"].items() if name not in argument_names},
    }
    if isinstance(schema.get("required"), list):
        variant["required"] = [name for name in schema["required"] if name not in argument_names]
    return variant


def _validate_argument_value(args_schema: type[BaseModel], owner: str, name: str, value: Any) -> Any:
    field = args_schema.model_fields.get(name)
    if field is None:
        raise ValueError(f"sub-agent '{owner}' has no argument '{name}'")
    adapter = TypeAdapter(Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation)
    try:
        return adapter.dump_python(adapter.validate_python(value), mode="json")
    except ValidationError as exc:
        raise ValueError("; ".join(error["msg"] for error in exc.errors())) from exc


class SubAgentArguments:
    """The tool-call arguments of a sub-agent class under one name, as workspace argument locks read them.

    Satisfies :class:`~framework.tools.argument_locks.ArgumentOwner` without building the sub-agent.
    """

    def __init__(self, implementation: type["SubAgent"], name: str) -> None:
        self.implementation = implementation
        self.name = name
        self.args_schema: type[BaseModel] = _args_schema(implementation, name)
        self.control_field_names = _control_field_names(implementation)

    def parameters_schema_without(self, argument_names: frozenset[str]) -> dict[str, Any]:
        return _catalog_parameters_schema_without(self.implementation, argument_names)

    def validate_argument_value(self, name: str, value: Any) -> Any:
        return _validate_argument_value(self.args_schema, self.name, name, value)


def sub_agent_tool_definition(
    implementation: type["SubAgent"], *, name: str, description: str | None
) -> dict[str, Any]:
    """``SubAgent.get_tool_definition()`` from metadata alone, without an instance."""
    return copy.deepcopy(_tool_definition(name, description, _catalog_input_schema_openai(implementation)))


@dataclasses.dataclass(frozen=True, slots=True)
class SubAgentDefinition:
    """Delegation contract that ``@sub_agent`` declares for a sub-agent class.

    ``parents`` are the agents bootstrap links this sub-agent under; ``input_model`` replaces the default
    ``message`` handoff schema; ``approval_config`` is the delegation approval default a tenant setting can override;
    ``evictable`` lets the hydration sweep stub stale results; ``progress_phrases`` rotate as inline status while
    the sub-agent runs.
    """

    parents: tuple[str, ...]
    input_model: type[BaseModel] | None
    approval_config: ApprovalConfig | None
    evictable: bool
    progress_phrases: tuple[ProgressPhrase, ...]


class SubAgent(Agent):
    """Sub-agent callable as a tool by parent agents."""

    _default_icon = "group"
    _sub_agent_definition: ClassVar[SubAgentDefinition] = SubAgentDefinition(
        parents=(),
        input_model=None,
        approval_config=None,
        evictable=True,
        progress_phrases=(),
    )

    # Display-surface parity with ``Tool`` so readers of the unified tool
    # registry can use direct attribute access on any entry. These are the
    # Tool-specific UI fields that have no SubAgent analogue; expose them as
    # ``None`` where the field's type is nullable downstream, or as an empty
    # collection where it isn't.
    # ``label`` already lives on ``Executable``.
    group: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        parent_agent_id: str | None = None,
        **config_overrides,
    ):
        """Initialize the SubAgent."""
        super().__init__(name=name, description=description, icon=icon, **config_overrides)
        self._id = str(uuid.uuid4())
        self.parent_agent_id = parent_agent_id
        # ``tool.tags`` is contractually ``list[str]`` on every tool-registry
        # entry (Tool sets ``self.tags = tags or []`` in its __init__).
        # Mirror that on SubAgent so tool-registry consumers never coerce None → [] at a call site.
        self.tags: list[str] = []
        # Part of the tool-protocol surface: ToolManager reads approval_config
        # (on Tool this is a constructor arg; on SubAgent it comes from the class definition).
        self.approval_config = type(self)._sub_agent_definition.approval_config

    @property
    def id(self) -> str:
        """Get the unique identifier for this sub-agent."""
        return self._id

    @property
    def role(self) -> ExecutionType:
        """Sub-agents have SUB_AGENT role."""
        return ExecutionType.SUB_AGENT

    @cached_property
    def control_field_names(self) -> frozenset[str]:
        """Control fields of this sub-agent: its tool-call controls plus the caller-only ones.

        Custom handoff models own any colliding field names, so a payload field
        named ``voice``, ``style``, or ``verbosity`` should remain structured
        business input when the custom model declares it.
        """
        return _control_field_names(type(self))

    @property
    def args_schema(self) -> type[BaseModel]:
        """Pydantic schema for tool calling — rejects unknown fields and caller-only controls.

        The parent model's schema is generated from it, and tool-call arguments and
        approval edits are validated against it.

        Exposed as ``args_schema`` so ``SubAgent`` satisfies the same
        tool-protocol surface as ``Tool`` and can be stored directly in
        ``ToolManager`` (no fake-Tool wrapper).
        """
        return self._args_schema_model

    @cached_property
    def _args_schema_model(self) -> type[BaseModel]:
        return _args_schema(type(self), self.name)

    @cached_property
    def input_schema_openai(self) -> dict[str, Any]:
        """OpenAI JSON-schema parameters block — same surface as ``Tool``."""
        return copy.deepcopy(_catalog_input_schema_openai(type(self)))

    def parameters_schema_without(self, argument_names: frozenset[str]) -> dict[str, Any]:
        """The parameter schema with ``argument_names`` (the workspace's locked arguments) left out."""
        return _catalog_parameters_schema_without(type(self), argument_names)

    def validate_argument_value(self, name: str, value: Any) -> Any:
        """``value`` as plain JSON data once argument ``name``'s own type accepts it.

        Raises:
            ValueError: The sub-agent has no such argument, or its type refuses ``value``.
        """
        return _validate_argument_value(self.args_schema, self.name, name, value)

    @cached_property
    def _tool_definition(self) -> dict[str, Any]:
        """Cached OpenAI function calling format. API verified: openai v1.x."""
        return _tool_definition(self.name, self.description, self.input_schema_openai)

    def get_tool_definition(self) -> dict[str, Any]:
        """Return a defensive copy of the OpenAI function-calling definition."""
        return copy.deepcopy(self._tool_definition)

    def _extract_message_from_tool_input(self, input_value: Any) -> Any:
        if not isinstance(input_value, str):
            return input_value

        args = safe_json_loads(input_value, context="sub_agent_input")
        if not isinstance(args, dict):
            return input_value

        # Strip this schema's active control fields; custom handoff fields with
        # the same names remain payload and reach the sub-agent prompt.
        payload_fields = {key: value for key, value in args.items() if key not in self.control_field_names}

        message = payload_fields.pop("message", None)
        has_message = isinstance(message, str) and message.strip()

        if not payload_fields:
            return message if has_message else input_value

        structured = json.dumps(payload_fields, ensure_ascii=False, sort_keys=True)
        if has_message:
            return f"{message}\n\nStructured input:\n{structured}"
        return f"Structured input:\n{structured}"

    async def execute_as_tool(
        self,
        message: Any | None = None,
        conversation_id: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        blocking: bool | None = None,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        reasoning_summary: str | None = None,
        show_reasoning: bool | None = None,
        voice: str | None = None,
        style: str | None = None,
        verbosity: str | None = None,
        parent_call_id: str | None = None,
        message_id: str | None = None,
        user_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        root_call_id: str | None = None,
        stream: bool = True,
        verbose: bool = False,
        cancellation_token: asyncio.Event | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        max_turns: int | None = None,
        selected_tools: list[str] | None = None,
        response_format: dict[str, Any] | None = None,
        guardrail_execution_plan: GuardrailExecutionPlan | None = None,
        prompt_background_job_scheduled: bool = False,
        guardrail_run_id: str | None = None,
        guardrail_user_prompt: str | None = None,
        persist_trace_phases: bool = False,
        request_context: RuntimeContext | None = None,
        initial_seq: int | None = None,
        seq_block_end: int | None = None,
        user_turn_started_at: datetime | None = None,
        execution_started_at: datetime | None = None,
        history_preloaded: bool = False,
        skip_initial_pending_injection_check: bool = False,
        is_blocking_sub_agent: bool = False,
        depth: int = 0,
        **kwargs,
    ) -> AsyncIterator[Event]:
        """Execute as a tool and yield events.

        Args:
            call_id: When called from a tool wrapper, use the wrapper's call_id
                     so nested tool calls have the correct parent.
            cancellation_token: Parent's cancellation token. Forwarded so a
                ``cancel_call`` on the root propagates into this sub-agent's
                ``_do`` loop (between turns, LLM chunks, tool dispatches).
                Required when a sub-agent is invoked from inside a tool
                (e.g. the ``model_council`` tool dispatching ``ModelCouncilAgent``):
                a fresh token registered under the sub-agent's own
                ``call_id`` would never receive the parent's cancel signal.
        """
        active_control_fields = self.control_field_names
        if "reasoning_effort" in kwargs and "reasoning_effort" in active_control_fields:
            raise TypeError("execute_as_tool takes the resolved reasoning=ReasoningConfig, not reasoning_effort")
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        if model is not None and "model" in active_control_fields:
            model = normalize_supported_model_id(model, field_name="sub-agent model override")
        if call_id is None:
            call_id = build_call_id("sub_agent")
        if root_call_id is None and parent_call_id is not None:
            root_call_id = parent_call_id
        # When a control field is NOT active for this sub-agent (a custom
        # handoff model owns the name), the value is business payload, not
        # infrastructure metadata: demote it into ``payload_kwargs`` so it
        # reaches the sub-agent prompt and clear the local so it isn't also
        # forwarded as a runtime control. Active control fields keep flowing
        # through their dedicated runtime params below. This protects direct
        # callers (anything not routed through the tool-call wrapper) from
        # leaking a stray ``model=``/``temperature=`` kwarg into the prompt.
        payload_kwargs = {k: v for k, v in kwargs.items() if k not in active_control_fields}
        control_locals = {
            "model": model,
            "temperature": temperature,
            "reasoning": reasoning,
            "include_reasoning": include_reasoning,
            "blocking": blocking,
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
        }
        for field_name, value in control_locals.items():
            if value is not None and field_name not in active_control_fields:
                payload_kwargs[field_name] = value
                control_locals[field_name] = None
        model = control_locals["model"]
        temperature = control_locals["temperature"]
        reasoning = control_locals["reasoning"]
        include_reasoning = control_locals["include_reasoning"]
        blocking = control_locals["blocking"]
        voice = control_locals["voice"]
        style = control_locals["style"]
        verbosity = control_locals["verbosity"]
        if (
            reasoning is not None
            and "reasoning" in active_control_fields
            and not isinstance(reasoning, ReasoningConfig)
        ):
            reasoning = ReasoningConfig.model_validate(reasoning)
        if payload_kwargs and type(self)._sub_agent_definition.input_model is None:
            unexpected_fields = ", ".join(sorted(payload_kwargs))
            raise ValueError(
                f"{self.name} accepts only `message` and sub-agent control fields; "
                f"unexpected payload field(s): {unexpected_fields}"
            )

        # Single extraction point for the delegated message. Merge any payload
        # kwargs into a JSON envelope, then run the SAME extraction the receiving
        # side used to apply in ``_do`` — exactly once, here. ``_do`` now trusts
        # its input verbatim, so a delegated message that is itself valid JSON
        # can never be re-parsed into "Structured input:" form downstream.
        if message is None:
            if not payload_kwargs:
                raise ValueError(
                    "execute_as_tool requires either `message` or non-control payload kwargs; "
                    "serializing an empty kwargs dict produces a meaningless `{}` LLM prompt."
                )
            message = json.dumps(payload_kwargs)
        elif payload_kwargs:
            message = json.dumps({"message": message, **payload_kwargs})
        message = self._extract_message_from_tool_input(message)
        run_request_context = (
            request_context.copy()
            if request_context is not None
            # A run with no request context has no resolved memory consent, so memory is off.
            else RuntimeContext(agent_invocation_mode=AgentInvocationMode.DELEGATED, memory_enabled=False)
        )
        delegated = run_request_context.agent_invocation_mode is AgentInvocationMode.DELEGATED
        if delegated:
            run_request_context.personalization = None
        previous_personalization = get_personalization() if delegated else None
        response_preference_overrides: dict[str, str] = {}
        if voice is not None and "voice" in active_control_fields:
            voice = validate_voice(voice)
            response_preference_overrides["voice"] = voice
        if style is not None and "style" in active_control_fields:
            style = validate_style(style)
            response_preference_overrides["style"] = style
        if verbosity is not None and "verbosity" in active_control_fields:
            verbosity = validate_verbosity(verbosity)
            response_preference_overrides["verbosity"] = verbosity
        if response_preference_overrides:
            merged_preferences = dict(run_request_context.agent_response_preferences)
            merged_preferences.update(response_preference_overrides)
            run_request_context.set_agent_response_preferences(merged_preferences)

        run_kwargs = {
            "input": message,
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id or call_id,
            "stream": stream,
            "verbose": verbose,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "user_id": user_id,
            "conversation_history": conversation_history,
            "history_preloaded": history_preloaded,
            "user_turn_started_at": user_turn_started_at,
            "skip_initial_pending_injection_check": skip_initial_pending_injection_check,
            "is_blocking_sub_agent": is_blocking_sub_agent,
            "initial_seq": initial_seq,
            "seq_block_end": seq_block_end,
            "execution_started_at": execution_started_at,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "verbosity": verbosity,
            "reasoning": reasoning,
            "include_reasoning": include_reasoning,
            "reasoning_summary": reasoning_summary,
            "show_reasoning": show_reasoning,
            "max_turns": max_turns,
            "selected_tools": selected_tools,
            "response_format": response_format,
            "guardrail_execution_plan": guardrail_execution_plan,
            "prompt_background_job_scheduled": prompt_background_job_scheduled,
            "guardrail_run_id": guardrail_run_id,
            "guardrail_user_prompt": guardrail_user_prompt,
            "request_context": run_request_context,
            "blocking": blocking if blocking is not None else True,
            "cancellation_token": cancellation_token,
            "persist_trace_phases": persist_trace_phases,
            "depth": depth,
        }
        try:
            if delegated:
                # Direct callers such as model_council bypass ToolExecutor's
                # runner wrapper. Enforce the same direct-only profile boundary
                # here, after validation so cleanup covers every failure path.
                set_personalization(None)
            async with contextlib.aclosing(self.run(**run_kwargs)) as events:
                async for event in events:
                    yield event
        finally:
            if delegated:
                set_personalization(previous_personalization)

    async def _do(self, input: Any, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """Override Agent._do to emit declared progress.

        ``input`` is already the extracted delegated message — extraction
        happens exactly once in ``execute_as_tool`` (the only entry point that
        receives the raw tool-call envelope), so ``_do`` trusts it verbatim and
        never re-parses, which keeps a JSON-valued message intact.

        Sub-agents that declare ``progress_updates`` on ``@sub_agent`` get an
        inline status pump that runs alongside the parent ``Agent._do`` loop.
        Each tick yields a live-stream ``Event.delta`` carrying the next
        ``ToolProgress`` payload from the declared rotation.
        """
        message = input
        phrases = type(self)._sub_agent_definition.progress_phrases
        if not phrases:
            async for event in super()._do(message, context, **kwargs):
                yield event
            return

        emitter = DeclarativeProgressEmitter(phrases)
        emitter.start()

        # ``async def ... yield ...`` returns an ``AsyncGenerator``; the
        # parent signature widens it to ``AsyncIterator`` so cast back here
        # to keep ``aclose()`` callable without a type: ignore.
        inner_iter = cast(AsyncGenerator[Event, None], super()._do(message, context, **kwargs))
        output_queue: asyncio.Queue[Event | object] = asyncio.Queue(maxsize=200)
        inner_done = object()
        inner_error: BaseException | None = None

        async def _forward_inner_events() -> None:
            nonlocal inner_error
            task = asyncio.current_task()
            assert task is not None
            try:
                # The same task must enter and close the agent loop: its scoped
                # ContextVar tokens cannot be reset by the wrapper's consumer.
                async with contextlib.aclosing(inner_iter):
                    async for event in inner_iter:
                        await output_queue.put(event)
            except asyncio.CancelledError as exc:
                inner_error = exc
            except BaseException as exc:  # noqa: BLE001 - transport control flow as well as failures across the task boundary.
                inner_error = exc
            finally:
                # A closing consumer no longer drains this bounded queue. Do
                # not deadlock cancellation trying to enqueue its sentinel.
                if not task.cancelling():
                    await output_queue.put(inner_done)

        progress_failed = object()
        progress_error: Exception | None = None

        async def _forward_progress_events() -> None:
            nonlocal progress_error
            try:
                while True:
                    payload = await emitter.queue.get()
                    await ensure_owned_seq_capacity(context)
                    await output_queue.put(progress_delta_event(payload, context))
            except Exception as exc:  # noqa: BLE001 - forward progress failures (e.g. SeqBlockExhausted) through the wrapper stream.
                progress_error = exc
                await output_queue.put(progress_failed)

        inner_task = asyncio.create_task(_forward_inner_events(), name=f"sub_agent_inner_{context.call_id}")
        progress_task = asyncio.create_task(_forward_progress_events(), name=f"sub_agent_progress_{context.call_id}")
        try:
            while True:
                queued = await output_queue.get()
                if queued is progress_failed:
                    raise cast(Exception, progress_error)
                if queued is inner_done:
                    if inner_error is not None:
                        raise inner_error
                    # Quiesce the progress pipeline BEFORE draining so no live
                    # producer can enqueue a late tick into ``output_queue``
                    # after it has been drained (which would be silently lost on
                    # teardown). Stop the emitter timer first (no new payloads
                    # land in ``emitter.queue``), then cancel the forwarder. With
                    # both stopped, ``output_queue`` holds exactly what the
                    # forwarder already moved and ``emitter.queue`` holds the
                    # residual it had not yet pulled — drain both, output first
                    # to preserve FIFO across the two queues.
                    await emitter.stop()
                    if not progress_task.done():
                        progress_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await progress_task
                    while not output_queue.empty():
                        pending = output_queue.get_nowait()
                        if pending is progress_failed:
                            raise cast(Exception, progress_error)
                        if pending is not inner_done:
                            yield cast(Event, pending)
                    while not emitter.queue.empty():
                        payload = emitter.queue.get_nowait()
                        await ensure_owned_seq_capacity(context)
                        yield progress_delta_event(payload, context)
                    break
                yield cast(Event, queued)
        finally:
            if not progress_task.done():
                progress_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await progress_task
            if not inner_task.done():
                inner_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await inner_task
            await emitter.stop()

    def to_dict(self) -> dict[str, Any]:
        """Convert sub-agent to dictionary."""
        return {
            **super().to_dict(),
            "id": self.id,
            "parent_agent_id": self.parent_agent_id,
            "tool_definition": self.get_tool_definition(),
            "sub_agent_type": "sub_agent",
        }
