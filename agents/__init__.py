"""Agent module initialization. Bootstraps AgentFactory registrations from decorator metadata."""

import importlib
import inspect
import os
import pkgutil
import sys

from framework.agents.agent_factory import AgentFactory
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _decorated_agent_name(agent_class: type) -> str:
    """Return the name stamped on the class by @agent / @sub_agent.

    Callers gate on ``_agent_config is not None`` first, and the decorator
    pipes through ``AgentConfig`` (Pydantic-validated, ``name: str`` required),
    so the attribute is guaranteed by the type contract.
    """
    return agent_class._agent_config.name


def register_agent_implementations() -> None:
    """Register all agent implementations with the factory from decorator config."""
    for agent_class in _discover_agent_implementations():
        agent_name = _decorated_agent_name(agent_class)
        AgentFactory.register_implementation(agent_name, agent_class)
    from framework.integrations.manifests import validate_integration_manifest_agent_bindings

    validate_integration_manifest_agent_bindings(AgentFactory.list_implementations().keys())


def _discover_agent_implementations() -> tuple[type, ...]:
    """Import ``agents/*.py`` and return decorated Agent/SubAgent classes.

    Ordering: root ``Agent`` (non-``SubAgent``) classes first, then
    sub-agents alphabetically. This is a stable structural rule so callers
    iterating ``AgentFactory`` see standalone/root agents before any
    sub-agent.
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
            agent_name = _decorated_agent_name(candidate)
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
            key=lambda cls: (issubclass(cls, SubAgent), _decorated_agent_name(cls)),
        )
    )


__all__ = ["register_agent_implementations"]


# Demo agents — registered only when explicitly enabled via env var.
if os.getenv("ATSCALE_DEMO_ENABLED") == "1":
    from demos.atscale_bmw import register_demo  # noqa: E402

    register_demo()

if os.getenv("XPLOR_DEMO_ENABLED") == "1":
    from demos.xplor_mariana_tek import register_demo as register_xplor_demo  # noqa: E402

    register_xplor_demo()
