"""The model and reasoning effort one sub-agent run is asked to use.

A delegation may name a chat ``model`` and a ``reasoning_effort`` for the sub-agent it calls, and a workspace admin
may fix either one on the sub-agent (``agents.metadata["locked_arguments"]``). A fixed argument is hidden from the
delegating agent, refused when it supplies one, and used in place of the call's own value.

An argument left unset keeps the sub-agent's own choice: its configured ``llm_config.model``, else the tenant model
waterfall, and its configured reasoning, else the effective model's catalog default. A parent run's model and
reasoning never reach the sub-agent. A named model or effort the run cannot use is refused with the values it can
use, never replaced.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
from typing import TYPE_CHECKING, Any

from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    accepted_reasoning_efforts,
    resolve_reasoning,
)
from framework.llm.response_formats import validate_response_format
from framework.models.executable import Event, EventType
from framework.tools.argument_locks import (
    LOCKED_ARGUMENTS_KEY,
    ArgumentOwner,
    ModelArgumentUnavailableError,
    address_locked_argument_refusal,
    refuse_supplied_locked_arguments,
    resolve_chat_model_argument,
    validate_locked_arguments,
)

if TYPE_CHECKING:
    from framework.agents.sub_agent import SubAgent

SUB_AGENT_DEFAULT = "the sub-agent's default"
# ``tool_response`` ``extra_metadata`` keys: the model and reasoning effort a delegation asked for (supplied or fixed
# by the workspace), recorded beside ``models_used`` and ``primary_reasoning_effort``, which record what ran.
REQUESTED_MODEL_KEY = "requested_model"
REQUESTED_REASONING_EFFORT_KEY = "requested_reasoning_effort"


@dataclasses.dataclass(frozen=True, slots=True)
class SubAgentRunChoice:
    """What one sub-agent run is asked to use.

    ``model`` and ``reasoning`` override the sub-agent's own configuration; ``None`` keeps it. ``requested`` holds the
    ``model`` and ``reasoning_effort`` argument values the call supplied or the workspace fixed.
    """

    model: str | None
    reasoning: ReasoningConfig | None
    requested: dict[str, str]

    def recorded_metadata(self) -> dict[str, str]:
        """The ``tool_response`` ``extra_metadata`` entries that record what this run was asked to use."""
        return recorded_request_metadata(self.requested)


_REQUESTED_ARGUMENT_KEYS = {"model": REQUESTED_MODEL_KEY, "reasoning_effort": REQUESTED_REASONING_EFFORT_KEY}


def recorded_request_metadata(requested: Mapping[str, str]) -> dict[str, str]:
    """The ``extra_metadata`` entries that record the ``model`` / ``reasoning_effort`` a sub-agent call asked for."""
    return {_REQUESTED_ARGUMENT_KEYS[name]: value for name, value in requested.items()}


def with_recorded_request(event: Event, *, call_id: str, recorded: Mapping[str, str]) -> Event:
    """``event`` with what the sub-agent call ``call_id`` asked for added beside its result, when it is that call's END.

    Only the END's ``result`` reaches the delegating agent, so a value the workspace fixed stays hidden from it.
    """
    if not recorded or event.type != EventType.END or event.call_id != call_id or not isinstance(event.content, dict):
        return event
    return dataclasses.replace(event, content={**event.content, **recorded})


def end_event_run_metadata(content: Mapping[str, Any]) -> dict[str, Any]:
    """The ``extra_metadata`` entries a call's own END content gives: the models it ran on, the primary reasoning
    effort, and for a sub-agent call what it asked for."""
    metadata: dict[str, Any] = {}
    models_used = content.get("models_used")
    if models_used:
        metadata["models_used"] = list(models_used)
        custom_metrics = content.get("custom_metrics")
        effort = custom_metrics.get("primary_reasoning_effort") if isinstance(custom_metrics, Mapping) else None
        if effort is not None:
            metadata["primary_reasoning_effort"] = effort
    metadata.update(recorded_requested_arguments(content))
    return metadata


def recorded_requested_arguments(extra_metadata: Mapping[str, Any]) -> dict[str, str]:
    """The requested-model entries a sub-agent call's ``tool_response`` ``extra_metadata`` recorded."""
    return {
        key: extra_metadata[key]
        for key in (REQUESTED_MODEL_KEY, REQUESTED_REASONING_EFFORT_KEY)
        if key in extra_metadata
    }


def sub_agent_locked_arguments(
    owner: ArgumentOwner, locked_arguments: object, *, lockable: frozenset[str]
) -> dict[str, Any]:
    """``locked_arguments`` as the sub-agent's own argument validation accepts them.

    ``lockable`` are the arguments a workspace may fix on this sub-agent: its ``model`` and ``reasoning_effort``
    controls, unless a custom handoff model owns the name.

    Raises:
        ValueError: The map is not an object, names an argument outside ``lockable``, or a value does not validate.
    """
    if isinstance(locked_arguments, Mapping):
        refused = sorted(set(locked_arguments) - lockable)
        if refused:
            raise ValueError(f"Sub-agent '{owner.name}' can fix only {sorted(lockable)}; it cannot fix {refused}")
    return validate_locked_arguments(owner, locked_arguments)


def configured_sub_agent_locked_arguments(sub_agent: SubAgent) -> dict[str, Any]:
    """The arguments a workspace fixed on ``sub_agent`` in its ``agents.metadata``; empty when it fixed none.

    Raises:
        ValueError: The stored map no longer validates against the sub-agent's arguments.
    """
    from framework.agents.sub_agent import SUB_AGENT_LOCKABLE_ARGUMENT_NAMES

    metadata = sub_agent.config.metadata
    if metadata is None or LOCKED_ARGUMENTS_KEY not in metadata:
        return {}
    return sub_agent_locked_arguments(
        sub_agent,
        metadata[LOCKED_ARGUMENTS_KEY],
        lockable=SUB_AGENT_LOCKABLE_ARGUMENT_NAMES & sub_agent.control_field_names,
    )


async def _running_model(sub_agent: SubAgent, model: str | None) -> str:
    """The model the run's turns resolve to, as ``Agent._prepare_run`` resolves it."""
    configured_format = sub_agent.config.llm_config.get("response_format")
    response_format = validate_response_format(configured_format) if configured_format is not None else None
    return (await sub_agent.resolve_turn_model(model, response_format=response_format)).model


async def resolve_sub_agent_run_choice(
    sub_agent: SubAgent,
    tool_args: Mapping[str, Any],
    locked_arguments: Mapping[str, Any],
    *,
    tool_name: str,
) -> SubAgentRunChoice:
    """Resolve the ``model`` and ``reasoning_effort`` one sub-agent call runs with.

    Raises:
        ToolValidationError: The call supplies an argument the workspace fixed.
        ModelArgumentUnavailableError: The model is not one the principal can run, or the model that runs does not
            accept the effort. A refusal of a fixed argument is addressed to the workspace admin.
    """
    refuse_supplied_locked_arguments(tool_name, tool_args, locked_arguments)
    decided = {**tool_args, **locked_arguments}
    requested = {
        name: decided[name]
        for name in ("model", "reasoning_effort")
        if name in sub_agent.control_field_names and decided.get(name) is not None
    }
    try:
        model = None
        if "model" in requested:
            resolved = await resolve_chat_model_argument(
                requested["model"],
                argument="model",
                tool_name=tool_name,
                purpose="run this sub-agent",
                omitted_uses=SUB_AGENT_DEFAULT,
            )
            model = resolved.model
        reasoning = None
        if "reasoning_effort" in requested:
            effort = requested["reasoning_effort"]
            running_model = await _running_model(sub_agent, model)
            spec = get_model_spec(running_model)
            reasoning = ReasoningConfig.from_effort(effort)
            try:
                resolve_reasoning(reasoning, spec)
            except ReasoningNotSupportedError as error:
                raise ModelArgumentUnavailableError(
                    tool_name=tool_name,
                    argument="reasoning_effort",
                    model=effort,
                    purpose=f"run this sub-agent on model '{running_model}'",
                    reason=f"{error}.",
                    alternatives=accepted_reasoning_efforts(spec),
                    omitted_uses=SUB_AGENT_DEFAULT,
                ) from error
    except ModelArgumentUnavailableError as error:
        address_locked_argument_refusal(error, locked_arguments)
        raise
    return SubAgentRunChoice(model=model, reasoning=reasoning, requested=requested)
