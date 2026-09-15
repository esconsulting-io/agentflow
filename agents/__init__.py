"""Agent module initialization. Bootstraps AgentFactory registrations from decorator metadata."""

import importlib
import inspect
import pkgutil
import sys

from framework.agents.agent_factory import AgentFactory
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def register_agent_implementations() -> None:
    """Register all agent implementations with the factory from decorator config."""
    for agent_class in _discover_agent_implementations():
        agent_name = agent_class._agent_config.name
        AgentFactory.register_implementation(agent_name, agent_class)


def _discover_agent_implementations() -> tuple[type, ...]:
    """Import ``agents/*.py`` and return decorated Agent/SubAgent classes.

    Ordering: ``MainAgent`` first, then other root ``Agent`` classes, then
    sub-agents. Each group after MainAgent is alphabetical. This keeps the
    framework entrypoint deterministic as more directly invokable roots are
    added.
    """
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent

    package = importlib.import_module(__name__)
    for _, module_name, is_pkg in pkgutil.iter_modules(package.__path__):
        if is_pkg or module_name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{module_name}")

    implementations: dict[str, type] = {}
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(f"{__name__}."):
            continue
        for _, candidate in inspect.getmembers(module, inspect.isclass):
            if candidate.__module__ != module_name:
                continue
            if not issubclass(candidate, Agent):
                continue
            if getattr(candidate, "_agent_config", None) is None:
                continue
            agent_name = candidate._agent_config.name
            existing = implementations.get(agent_name)
            if existing is not None and existing is not candidate:
                raise ValueError(
                    f"Duplicate @agent/@sub_agent registration for name {agent_name!r}: "
                    f"{existing.__module__}.{existing.__name__} and {candidate.__module__}.{candidate.__name__}"
                )
            implementations[agent_name] = candidate

    return tuple(
        sorted(
            implementations.values(),
            key=lambda cls: (
                issubclass(cls, SubAgent),
                cls._agent_config.name != "MainAgent",
                cls._agent_config.name,
            ),
        )
    )


__all__ = ["register_agent_implementations"]
