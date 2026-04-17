"""
Context module discovery — entity resolvers only.

Prompt blocks moved to the top-level ``prompts/`` directory and are now
loaded by ``framework.prompts.discovery.discover_prompts``. This module
still scans ``framework/context/resolvers/`` to trigger
``@entity_resolver`` decorators for ``@mention`` dereferencing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import pkgutil


@dataclass(slots=True)
class ContextDiscoveryResult:
    loaded_modules: list[str] = field(default_factory=list)
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_modules)

    @property
    def failed_count(self) -> int:
        return len(self.failed_modules)


def _scan_package(package_name: str, result: ContextDiscoveryResult) -> None:
    try:
        package = importlib.import_module(package_name)
    except ImportError as exc:
        result.failed_modules[package_name] = str(exc)
        return

    if not hasattr(package, "__path__"):
        return

    for _, name, _ in pkgutil.iter_modules(package.__path__):
        full_name = f"{package_name}.{name}"
        try:
            importlib.import_module(full_name)
            result.loaded_modules.append(full_name)
        except ImportError as exc:
            result.failed_modules[full_name] = str(exc)


def import_context_modules() -> ContextDiscoveryResult:
    """Discover and import all entity resolver modules."""
    result = ContextDiscoveryResult()
    _scan_package("framework.context.resolvers", result)
    return result
