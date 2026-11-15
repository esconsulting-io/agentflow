"""The ``@agent`` decorator and the ``AgentConfig`` construction it shares with ``@sub_agent``."""

from collections.abc import Callable
import inspect
from typing import Any, TypeVar

from framework.agents.agent import Agent, AgentDefinition
from framework.agents.sub_agent import SubAgent
from framework.decorators.exceptions import DefinitionKind, InvalidDefinitionError
from framework.llm.model_registry import validate_model_response_format
from framework.models.agent_models import AgentConfig

AgentClass = TypeVar("AgentClass", bound=type[Agent])


def build_agent_config(
    kind: DefinitionKind,
    cls: type,
    *,
    agent_name: str,
    description: str | None,
    icon: str,
    icon_type: str | None,
    enable_reflection: bool,
    optional_settings: dict[str, Any],
) -> AgentConfig:
    """Build the ``AgentConfig`` an ``@agent`` or ``@sub_agent`` declaration stores on its class.

    The description is ``description`` or else the first line of the class docstring. ``optional_settings`` holds
    the decorator's optional ``AgentConfig`` fields; a ``None`` value is omitted so ``AgentConfig`` keeps its
    default. ``AgentConfig`` validates ``llm_config``; this function adds the check that a declared model can
    enforce the declared ``response_format``.

    Raises:
        InvalidDefinitionError: No description, or a setting ``AgentConfig`` or the model registry rejects.
    """
    if description is None:
        docstring = inspect.getdoc(cls)
        description = docstring.split("\n")[0].strip() if docstring else None
    if not description:
        raise InvalidDefinitionError(kind, agent_name, "needs a description= argument or a class docstring")
    config_kwargs: dict[str, Any] = {
        "name": agent_name,
        "description": description,
        "icon": icon,
        "icon_type": icon_type or "heroicon",
        "enable_reflection": enable_reflection,
        **{field: value for field, value in optional_settings.items() if value is not None},
    }
    try:
        config = AgentConfig(**config_kwargs)
        if "model" in config.llm_config:
            validate_model_response_format(config.llm_config["model"], config.llm_config.get("response_format"))
    except ValueError as exc:
        raise InvalidDefinitionError(kind, agent_name, str(exc)) from exc
    return config


def agent(
    *,
    agent_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    llm_config: dict[str, Any] | None = None,
    icon: str,
    icon_type: str | None = None,
    label: str | None = None,
    admin_only: bool = False,
    tenant_configurable_llm: bool = False,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = None,
    enable_reflection: bool = False,
    max_reflection_attempts: int | None = None,
    reflection_model: str | None = None,
) -> Callable[[AgentClass], AgentClass]:
    """Declare an ``Agent`` class's code-owned configuration.

    The decorator stores an ``AgentConfig`` on ``cls._agent_config`` and an ``AgentDefinition`` on
    ``cls._agent_definition``. The class is registered separately, through ``AgentFactory.register_implementation``.
    Sub-agent classes use ``@sub_agent``. An argument left as ``None`` keeps the ``AgentConfig`` default.

    Args:
        agent_id: Agent id (UUID) to persist the agent under.
        name: Agent name. Defaults to the class name.
        description: Agent description. Defaults to the first line of the class docstring.
        llm_config: LLM settings, such as ``model`` and ``response_format``. Without a ``model`` the tenant's
            model selection picks one per run.
        icon: ``SIcon`` icon key for UI display.
        icon_type: Icon type. Defaults to "heroicon".
        label: Display label, used when the tenant has not renamed the agent.
        admin_only: Whether only a verified control-plane admin may list and run the agent. Customer runtime
            sessions never see it.
        tenant_configurable_llm: Whether tenant admins can change this agent's model and sampling settings.
        voice: Default response voice.
        style: Default response style.
        verbosity: Default response verbosity.
        enable_reflection: Whether a reflection judge reviews the agent's answers.
        max_reflection_attempts: Maximum reflection attempts per answer.
        reflection_model: Model the reflection judge uses. Defaults to the tenant's reflection model.

    Raises:
        InvalidDefinitionError: The class is not an ``Agent``, is a ``SubAgent``, or the arguments do not form a
            valid ``AgentConfig``.

    Example::

        @agent(name="ResearchAgent", description="Researches companies.", icon="magnifying_glass")
        class ResearchAgent(Agent):
            pass
    """

    def decorator(cls: AgentClass) -> AgentClass:
        agent_name = name or cls.__name__

        if not issubclass(cls, Agent):
            raise InvalidDefinitionError("agent", agent_name, f"class '{cls.__name__}' must inherit from Agent")
        if issubclass(cls, SubAgent):
            raise InvalidDefinitionError(
                "agent", agent_name, f"class '{cls.__name__}' inherits from SubAgent; use @sub_agent"
            )
        if type(admin_only) is not bool:
            raise InvalidDefinitionError("agent", agent_name, "admin_only must be a boolean")

        cls._agent_config = build_agent_config(
            "agent",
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
            },
        )
        cls._agent_definition = AgentDefinition(admin_only=admin_only)

        return cls

    return decorator
