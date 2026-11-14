"""The ``@sub_agent`` decorator: declare a ``SubAgent`` class's configuration and delegation contract."""

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel

from framework.agents.sub_agent import SubAgent, SubAgentDefinition
from framework.artifacts.defaults import normalize_progress_phrases
from framework.content_layout import validate_agent_names
from framework.decorators.agent import build_agent_config
from framework.decorators.exceptions import InvalidDefinitionError
from framework.decorators.tool import ApprovalConfigInput, _process_approval_config
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY
from framework.registry import tool_registry

SubAgentClass = TypeVar("SubAgentClass", bound=type[SubAgent])


def sub_agent(
    *,
    agent_id: str | None = None,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    parents: str | list[str] | None = None,
    input_model: type[BaseModel] | None = None,
    llm_config: dict[str, Any] | None = None,
    icon: str,
    icon_type: str | None = None,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = DEFAULT_SUB_AGENT_VERBOSITY,
    exclude_prompt_block_ids: tuple[str, ...] | list[str] = (),
    enable_reflection: bool = False,
    max_reflection_attempts: int | None = None,
    reflection_model: str | None = None,
    tenant_configurable_llm: bool = False,
    require_approval: ApprovalConfigInput = False,
    evictable: bool = True,
    progress_updates: tuple[Any, ...] | list[Any] = (),
) -> Callable[[SubAgentClass], SubAgentClass]:
    """Declare a ``SubAgent`` class's code-owned configuration and delegation contract.

    The decorator stores an ``AgentConfig`` on ``cls._agent_config`` and a ``SubAgentDefinition`` on
    ``cls._sub_agent_definition``, and records the sub-agent's ``evictable`` flag in the tool registry. The class is
    registered separately, through ``AgentFactory.register_implementation``; tenant bootstrap links it under each of
    ``parents``. An argument left as ``None`` keeps the ``AgentConfig`` default.

    Args:
        agent_id: Agent id (UUID) to persist the sub-agent under.
        name: Sub-agent name. Defaults to the class name.
        label: Display label, used when the tenant has not renamed the sub-agent.
        description: Description parents see in the delegation tool. Defaults to the first line of the class
            docstring.
        parents: Name, or list of names, of the agents that may delegate to this sub-agent.
        input_model: Pydantic model that replaces the default ``message`` handoff schema.
        llm_config: LLM settings, such as ``model`` and ``response_format``. Without a ``model`` the tenant's
            model selection picks one per run.
        icon: ``SIcon`` icon key for UI display.
        icon_type: Icon type. Defaults to "heroicon".
        voice: Default response voice.
        style: Default response style.
        verbosity: Default response verbosity. Defaults to ``DEFAULT_SUB_AGENT_VERBOSITY``.
        exclude_prompt_block_ids: Configurable prompt blocks left out of the seeded defaults. They stay in the
            catalog for tenant customization.
        enable_reflection: Whether a reflection judge reviews the sub-agent's answers.
        max_reflection_attempts: Maximum reflection attempts per answer.
        reflection_model: Model the reflection judge uses. Defaults to the tenant's reflection model.
        tenant_configurable_llm: Whether the tenant owns the sub-agent's ``llm_config``; bootstrap then preserves
            tenant updates.
        require_approval: Whether delegating needs user approval: a bool, an ``ApprovalConfig``, or the
            ``ApprovalConfig`` fields as a dict. A tenant setting can override it.
        evictable: Whether conversation hydration may replace a large, stale result of this sub-agent with an
            eviction marker.
        progress_updates: ``ProgressPhrase`` entries (or ``(phase, status)`` pairs) shown in rotation while the
            sub-agent runs.

    Raises:
        InvalidDefinitionError: The class is not a ``SubAgent``, or the arguments do not form a valid
            ``AgentConfig`` or ``SubAgentDefinition``.

    Example::

        @sub_agent(
            name="ResearchAgent",
            description="Researches companies.",
            icon="magnifying_glass",
            parents=[MAIN_AGENT_NAME],
        )
        class ResearchAgent(SubAgent):
            pass
    """

    def decorator(cls: SubAgentClass) -> SubAgentClass:
        agent_name = name or cls.__name__

        if not issubclass(cls, SubAgent):
            raise InvalidDefinitionError("sub-agent", agent_name, f"class '{cls.__name__}' must inherit from SubAgent")
        if type(tenant_configurable_llm) is not bool:
            raise InvalidDefinitionError("sub-agent", agent_name, "tenant_configurable_llm must be a boolean")
        if type(evictable) is not bool:
            raise InvalidDefinitionError("sub-agent", agent_name, "evictable must be a boolean")
        if input_model is not None and not (isinstance(input_model, type) and issubclass(input_model, BaseModel)):
            raise InvalidDefinitionError("sub-agent", agent_name, "input_model must be a pydantic BaseModel subclass")

        cls._agent_config = build_agent_config(
            "sub-agent",
            cls,
            agent_name=agent_name,
            description=description,
            icon=icon,
            icon_type=icon_type,
            enable_reflection=enable_reflection,
            optional_settings={
                "llm_config": llm_config,
                "max_reflection_attempts": max_reflection_attempts,
                "reflection_model": reflection_model,
                "voice": voice,
                "style": style,
                "verbosity": verbosity,
                "id": agent_id,
                "label": label,
                "tenant_configurable_llm": tenant_configurable_llm,
                "exclude_prompt_block_ids": exclude_prompt_block_ids,
            },
        )
        try:
            definition = SubAgentDefinition(
                parents=tuple(validate_agent_names(parents, field_name="parents", allow_single=True)),
                input_model=input_model,
                approval_config=_process_approval_config(require_approval),
                evictable=evictable,
                progress_phrases=normalize_progress_phrases(progress_updates, owner_label="@sub_agent"),
            )
        except (ValueError, TypeError) as exc:
            raise InvalidDefinitionError("sub-agent", agent_name, str(exc)) from exc
        cls._sub_agent_definition = definition
        tool_registry.register_sub_agent_evictability(agent_name, definition.evictable)

        return cls

    return decorator
