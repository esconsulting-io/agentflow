"""
Tool module discovery and import utilities.

This centralizes the app's "import tools by scanning packages" behavior so it can
be reused and tested without duplicating logic in startup code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import pkgutil
from types import ModuleType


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

    def raise_for_failures(self) -> None:
        """Raise when any discovered tool module failed to import."""
        if self.failed_modules:
            raise ToolDiscoveryError(self)


class ToolDiscoveryError(Exception):
    """Raised when strict tool discovery finds import failures."""

    def __init__(self, result: ToolDiscoveryResult) -> None:
        self.result = result
        failures = "; ".join(f"{module}: {error}" for module, error in sorted(result.failed_modules.items()))
        super().__init__(f"Failed to import {result.failed_count} tool module(s): {failures}")


def _error_message(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _import_module(module_name: str, result: ToolDiscoveryResult) -> ModuleType | None:
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - import-time failures can be arbitrary
        result.failed_modules[module_name] = _error_message(exc)
        return None

    result.loaded_modules.append(module_name)
    return module


def _load_tool_registration_hooks() -> None:
    # Import for registration side effects: cached-result descriptions are
    # attached before code tools register during discovery.
    from framework.tools import result_summarizers as _result_summarizers  # noqa: F401


def _scan_package(package_name: str, result: ToolDiscoveryResult, package: ModuleType | None = None) -> None:
    package = package or _import_module(package_name, result)
    if package is None or not hasattr(package, "__path__"):
        return

    for _, name, is_pkg in pkgutil.iter_modules(package.__path__):
        if name.startswith("_"):
            continue

        full_name = f"{package_name}.{name}"
        module = _import_module(full_name, result)
        if module is not None and is_pkg:
            _scan_package(full_name, result, module)


def import_tool_modules(package: str = "tools", *, raise_on_failure: bool = True) -> ToolDiscoveryResult:
    """
    Recursively import tool modules under a package.

    Import-time decorators register tools as modules load. Strict mode is the
    default so framework/system tool failures do not silently ship a partial
    registry; tests and exploratory scripts can opt into result-only behavior.
    """
    _load_tool_registration_hooks()
    result = ToolDiscoveryResult()
    _scan_package(package, result)

    if raise_on_failure:
        result.raise_for_failures()

    return result


def import_internal_tool_modules(*, raise_on_failure: bool = True) -> ToolDiscoveryResult:
    """
    Import core catalog tool modules in a deterministic order.

    This reduces reliance on lazy side-effect imports in `Agent` initialization.
    """
    _load_tool_registration_hooks()
    result = ToolDiscoveryResult()
    for module in (
        "tools.internal.retrieval",
        "tools.internal.planning",
        "tools.internal.plan_update",
        "tools.internal.ask_question",
        "tools.internal.load_skill",
        "tools.internal.load_artifact_spec",
        "tools.internal.validate_artifact",
        "tools.internal.cached_result",
    ):
        _import_module(module, result)

    if raise_on_failure:
        result.raise_for_failures()

    return result
