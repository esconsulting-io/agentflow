"""
Context module discovery — entity resolvers only.

Prompt blocks moved to the top-level ``prompts/`` directory and are now
loaded by ``framework.prompts.discovery.discover_prompts``. This module
still scans ``framework/context/resolvers/`` to trigger
``@entity_resolver`` decorators for ``@mention`` dereferencing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib
import importlib.util
from pathlib import Path
import pkgutil
import sys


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


def _error_message(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _scan_package(package_name: str, result: ContextDiscoveryResult) -> None:
    try:
        package = importlib.import_module(package_name)
    except Exception as exc:  # noqa: BLE001 - import-time failures can be arbitrary
        result.failed_modules[package_name] = _error_message(exc)
        return

    if not hasattr(package, "__path__"):
        return

    for _, name, _ in pkgutil.iter_modules(package.__path__):
        full_name = f"{package_name}.{name}"
        try:
            importlib.import_module(full_name)
            result.loaded_modules.append(full_name)
        except Exception as exc:  # noqa: BLE001 - import-time failures can be arbitrary
            result.failed_modules[full_name] = _error_message(exc)


def _scan_path(root: Path, result: ContextDiscoveryResult) -> None:
    for path in sorted(root.glob("*.py"), key=lambda p: p.name):
        if path.name.startswith("_"):
            continue
        loaded_module = _loaded_module_for_path(path)
        if loaded_module is not None:
            result.loaded_modules.append(loaded_module)
            continue
        module_name = _external_resolver_module_name(path)
        if module_name in sys.modules:
            result.loaded_modules.append(str(path))
            continue
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load resolver module from {path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            result.loaded_modules.append(str(path))
        except Exception as exc:  # noqa: BLE001 - import-time failures can be arbitrary
            sys.modules.pop(module_name, None)
            result.failed_modules[str(path)] = _error_message(exc)


def _external_resolver_module_name(path: Path) -> str:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"_external_entity_resolvers.{digest}_{path.stem}"


def _loaded_module_for_path(path: Path) -> str | None:
    resolved = path.resolve()
    for module_name, module in list(sys.modules.items()):
        origin = getattr(getattr(module, "__spec__", None), "origin", None) or getattr(module, "__file__", None)
        if origin and Path(origin).resolve() == resolved:
            return module_name
    return None


def import_context_modules() -> ContextDiscoveryResult:
    """Discover and import all entity resolver modules."""
    result = ContextDiscoveryResult()
    _scan_package("framework.context.resolvers", result)
    from framework.content_paths import (
        base_entity_resolver_roots,
        bundled_content_pack_entity_resolver_roots,
        extension_entity_resolver_roots,
    )

    for root in [
        *base_entity_resolver_roots(),
        *bundled_content_pack_entity_resolver_roots(),
        *extension_entity_resolver_roots(),
    ]:
        _scan_path(root, result)
    return result
