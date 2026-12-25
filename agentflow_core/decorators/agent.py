"""The ``@agent`` decorator and the ``AgentConfig`` construction it shares with ``@sub_agent``."""

from collections.abc import Callable
import inspect
from typing import TYPE_CHECKING, Any, TypeVar

from agentflow_core.decorators.exceptions import DefinitionKind, InvalidDefinitionError
from agentflow_core.llm.model_registry import validate_model_response_format
from agentflow_core.models.agent_models import AgentAccess, AgentConfig

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent

AgentClass = TypeVar("AgentClass", bound="type[Agent]")


def build_agent_config(
    kind: DefinitionKind,
    cls: type,
    *,
    agent_name: str,
    description: str | None,
    icon: str,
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
    label: str | None = None,
    admin_only: bool = False,
    authors_only: bool = False,
    tenant_configurable_llm: bool = False,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = None,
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
        label: Display label, used when the tenant has not renamed the agent.
        admin_only: Whether only a verified control-plane admin may list and run the agent. Customer runtime
            sessions never see it.
        authors_only: Whether only signed-in users acting directly may list and run the agent; customer runtime
            sessions never see it.
        tenant_configurable_llm: Whether tenant admins can change this agent's model and sampling settings.
        voice: Default response voice.
        style: Default response style.
        verbosity: Default response verbosity.

    Raises:
        InvalidDefinitionError: The class is not an ``Agent``, is a ``SubAgent``, or the arguments do not form a
            valid ``AgentConfig``.

    Example::

        @agent(name="ResearchAgent", description="Researches companies.", icon="magnifying_glass")
        class ResearchAgent(Agent):
            pass
    """

    def decorator(cls: AgentClass) -> AgentClass:
        from agentflow_core.agents.agent import (  # noqa: PLC0415  # LAYER-1[provider-runtime]: extension discovery must work before the provider and agent runtime is initialized
            Agent,
            AgentDefinition,
        )
        from agentflow_core.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1[provider-runtime]: extension discovery must work before the provider and agent runtime is initialized
            SubAgent,
        )

        agent_name = name or cls.__name__

        if not issubclass(cls, Agent):
            raise InvalidDefinitionError("agent", agent_name, f"class '{cls.__name__}' must inherit from Agent")
        if issubclass(cls, SubAgent):
            raise InvalidDefinitionError(
                "agent", agent_name, f"class '{cls.__name__}' inherits from SubAgent; use @sub_agent"
            )
        if type(admin_only) is not bool or type(authors_only) is not bool or (admin_only and authors_only):
            raise InvalidDefinitionError(
                "agent", agent_name, "admin_only and authors_only must be booleans, at most one of them true"
            )
        access: AgentAccess = "admins" if admin_only else "agent_authors" if authors_only else "everyone"

        cls._agent_config = build_agent_config(
            "agent",
            cls,
            agent_name=agent_name,
            description=description,
            icon=icon,
            optional_settings={
                "llm_config": llm_config,
                "voice": voice,
                "style": style,
                "verbosity": verbosity,
                "id": agent_id,
                "label": label,
                "tenant_configurable_llm": tenant_configurable_llm,
            },
        )
        cls._agent_definition = AgentDefinition(access=access)

        return cls

    return decorator
