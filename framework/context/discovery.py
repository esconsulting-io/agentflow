"""
Context module discovery.

Mirrors ``framework.tools.discovery.import_tool_modules`` — scans
``framework/context/blocks/`` and ``framework/context/resolvers/`` to
trigger ``@context_block`` and ``@entity_resolver`` decorators.
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass, field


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
    except (ImportError) as exc:
        result.failed_modules[package_name] = str(exc)
        return

    if not hasattr(package, "__path__"):
        return

    for _, name, _ in pkgutil.iter_modules(package.__path__):
        full_name = f"{package_name}.{name}"
        try:
            importlib.import_module(full_name)
            result.loaded_modules.append(full_name)
        except (ImportError) as exc:
            result.failed_modules[full_name] = str(exc)


def import_context_modules() -> ContextDiscoveryResult:
    """Discover and import all context block and entity resolver modules."""
    result = ContextDiscoveryResult()
    _scan_package("framework.context.blocks", result)
    _scan_package("framework.context.resolvers", result)
    return result
