"""Discover decorated agent implementations from an explicitly composed Python package."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys

import agentflow_core.agents as agent_types
from agentflow_core.config.agent_identity import is_main_agent_name


def discover_agent_implementations(package_name: str) -> dict[str, type[agent_types.Agent]]:
    """Import the package's direct modules and return decorated Agent/SubAgent classes.

    Ordering: ``MainAgent`` first, then other root ``Agent`` classes, then
    sub-agents. Each group after MainAgent is alphabetical. This keeps the
    framework entrypoint deterministic as more directly invokable roots are
    added.
    """
    package = importlib.import_module(package_name)
    package_name = package.__name__
    for _, module_name, is_pkg in pkgutil.iter_modules(package.__path__):
        if is_pkg or module_name.startswith("_"):
            continue
        importlib.import_module(f"{package_name}.{module_name}")

    implementations: dict[str, type[agent_types.Agent]] = {}
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(f"{package_name}."):
            continue
        for _, candidate in inspect.getmembers(module, inspect.isclass):
            if candidate.__module__ != module_name:
                continue
            if not issubclass(candidate, agent_types.Agent):
                continue
            configuration = candidate._agent_config
            if configuration is None:
                continue
            agent_name = configuration.name
            existing = implementations.get(agent_name)
            if existing is not None and existing is not candidate:
                raise ValueError(
                    f"Duplicate @agent/@sub_agent registration for name {agent_name!r}: "
                    f"{existing.__module__}.{existing.__name__} and {candidate.__module__}.{candidate.__name__}"
                )
            implementations[agent_name] = candidate

    return dict(
        sorted(
            implementations.items(),
            key=lambda item: (
                issubclass(item[1], agent_types.SubAgent),
                not is_main_agent_name(item[0]),
                item[0],
            ),
        )
    )


def register_agent_package(package_name: str) -> None:
    """Invoke an installation package's explicit agent/default composition entrypoint."""
    package = importlib.import_module(package_name)
    result = package.register_agent_implementations()
    if result is not None:
        raise TypeError(f"{package_name}.register_agent_implementations must return None")
