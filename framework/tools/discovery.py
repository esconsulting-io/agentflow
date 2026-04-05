"""
Tool module discovery and import utilities.

This centralizes the app's "import tools by scanning packages" behavior so it can
be reused and tested without duplicating logic in startup code.
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass, field


@dataclass(slots=True)
class ToolDiscoveryResult:
    loaded_modules: list[str] = field(default_factory=list)
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_modules)

    @property
    def failed_count(self) -> int:
        return len(self.failed_modules)


def import_tool_modules(package: str = "tools") -> ToolDiscoveryResult:
    """
    Best-effort import of tool modules under a package.

    This preserves current behavior: errors importing individual tool modules do
    not stop startup; failures are captured in the result.
    """
    result = ToolDiscoveryResult()

    tools_package = importlib.import_module(package)
    if not hasattr(tools_package, "__path__"):
        return result

    package_paths = list(tools_package.__path__)
    for _, name, is_pkg in pkgutil.iter_modules(package_paths):
        full_name = f"{package}.{name}"
        try:
            importlib.import_module(full_name)
            result.loaded_modules.append(full_name)
        except (ImportError) as e:
            result.failed_modules[full_name] = str(e)
            continue

        if not is_pkg:
            continue

        try:
            sub_package = importlib.import_module(full_name)
        except (ImportError) as e:
            result.failed_modules[full_name] = str(e)
            continue

        if not hasattr(sub_package, "__path__"):
            continue

        for _, sub_name, _ in pkgutil.iter_modules(sub_package.__path__):
            sub_full_name = f"{full_name}.{sub_name}"
            try:
                importlib.import_module(sub_full_name)
                result.loaded_modules.append(sub_full_name)
            except (ImportError) as e:
                result.failed_modules[sub_full_name] = str(e)

    return result


def import_internal_capability_modules() -> ToolDiscoveryResult:
    """
    Import core capability modules in a deterministic order.

    This reduces reliance on lazy side-effect imports in `Agent` initialization.
    """
    result = ToolDiscoveryResult()
    for module in (
        "tools.internal.retrieval",
        "tools.internal.planning",
        "tools.internal.reflection",
        "tools.internal.plan_update",
        "tools.internal.ask_question",
        "tools.internal.load_skill",
        "tools.internal.cached_result",
    ):
        try:
            importlib.import_module(module)
            result.loaded_modules.append(module)
        except (ImportError) as e:
            result.failed_modules[module] = str(e)
    return result
