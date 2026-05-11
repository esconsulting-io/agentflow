"""Agent module initialization. Bootstraps AgentFactory registrations from decorator metadata."""

import importlib
import inspect
import os
import pkgutil
import sys

from agents.emails_agent import EmailsAgent
from agents.jedi_agent import JediAgent
from agents.main_agent import MainAgent
from agents.meetings_agent import MeetingsAgent
from agents.records_agent import RecordsAgent
from agents.research_agent import ResearchAgent
from agents.snowflake_agent import SnowflakeAgent
from agents.tasks_agent import TasksAgent
from framework.agents.agent_factory import AgentFactory
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_EXPORTED_AGENT_IMPLEMENTATIONS = (
    MainAgent,
    MeetingsAgent,
    EmailsAgent,
    RecordsAgent,
    TasksAgent,
    ResearchAgent,
    JediAgent,
    SnowflakeAgent,
)


def _decorated_agent_name(agent_class: type) -> str:
    config = getattr(agent_class, "_agent_config", None)
    agent_name = getattr(config, "name", None)
    if not isinstance(agent_name, str) or not agent_name:
        raise ValueError(f"Agent class {agent_class.__name__} is missing decorator configuration")
    return agent_name


def register_agent_implementations() -> None:
    """
    Register all agent implementations with the factory from decorator config.
    """
    for agent_class in _discover_agent_implementations():
        agent_name = _decorated_agent_name(agent_class)
        AgentFactory.register_implementation(agent_name, agent_class)


def _discover_agent_implementations() -> tuple[type, ...]:
    """Import ``agents/*.py`` and return decorated Agent/SubAgent classes."""
    from framework.agents.agent import Agent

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
            config = getattr(candidate, "_agent_config", None)
            if config is None:
                continue
            agent_name = _decorated_agent_name(candidate)
            existing = implementations.get(agent_name)
            if existing is not None and existing is not candidate:
                raise ValueError(
                    f"Duplicate @agent/@sub_agent registration for name {agent_name!r}: "
                    f"{existing.__module__}.{existing.__name__} and {candidate.__module__}.{candidate.__name__}"
                )
            implementations[agent_name] = candidate

    # Preserve the current explicit ordering first, then append any newly added
    # system agent modules so bootstrap remains stable while discovery removes
    # the manual-registration footgun.
    ordered: list[type] = []
    seen: set[str] = set()
    for candidate in _EXPORTED_AGENT_IMPLEMENTATIONS:
        agent_name = _decorated_agent_name(candidate)
        if agent_name in implementations:
            ordered.append(implementations[agent_name])
            seen.add(agent_name)
    for agent_name in sorted(set(implementations) - seen):
        ordered.append(implementations[agent_name])
    return tuple(ordered)


__all__ = [
    "MainAgent",
    "MeetingsAgent",
    "EmailsAgent",
    "RecordsAgent",
    "TasksAgent",
    "ResearchAgent",
    "JediAgent",
    "SnowflakeAgent",
    "register_agent_implementations",
]


# Demo agents — registered only when explicitly enabled via env var.
# See demos/atscale_bmw/__init__.py for the prod fail-loud guard.
if os.getenv("ATSCALE_DEMO_ENABLED") == "1":
    import demos.atscale_bmw  # noqa: F401, E402 — side-effect import registers agent + tools
