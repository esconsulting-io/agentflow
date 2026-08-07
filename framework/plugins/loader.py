"""Import and validate AgentFlow plugin extension modules."""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import re

from framework.logging.enhanced_logger import get_logger
from framework.plugins.contributions import extension_contribution_registry
from framework.plugins.defaults import register_default_providers
from framework.plugins.registry import (
    PluginProviderSelection,
    PluginRegistry,
    plugin_registry,
)
from framework.security.redaction import redact_text

logger = get_logger()

_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


class PluginModuleLoadError(RuntimeError):
    """Raised when one or more configured plugin modules cannot be imported."""


@dataclass(frozen=True, slots=True)
class PluginLoadResult:
    """Summary of extension modules imported for plugin registration side effects."""

    loaded_modules: tuple[str, ...] = ()
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_modules)

    @property
    def failed_count(self) -> int:
        return len(self.failed_modules)


def _normalize_module_names(module_names: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_name in module_names:
        if not isinstance(raw_name, str):
            raise ValueError("AGENTFLOW_EXTENSION_MODULES entries must be importable module paths")
        module_name = raw_name.strip()
        if not module_name:
            raise ValueError("AGENTFLOW_EXTENSION_MODULES cannot include empty module paths")
        if not _MODULE_NAME_RE.fullmatch(module_name):
            raise ValueError(f"Invalid AGENTFLOW_EXTENSION_MODULES entry {raw_name!r}")
        if module_name not in seen:
            normalized.append(module_name)
            seen.add(module_name)
    return tuple(normalized)


def import_plugin_modules(
    module_names: list[str] | tuple[str, ...],
    *,
    raise_on_failure: bool = True,
) -> PluginLoadResult:
    """Import configured extension modules in deterministic order."""

    loaded_modules: list[str] = []
    failed_modules: dict[str, str] = {}

    for module_name in _normalize_module_names(module_names):
        try:
            importlib.import_module(module_name)
            loaded_modules.append(module_name)
        except Exception as exc:  # noqa: BLE001 - import side effects can raise arbitrary plugin errors
            failed_modules[module_name] = redact_text(f"{type(exc).__name__}: {exc}")

    result = PluginLoadResult(loaded_modules=tuple(loaded_modules), failed_modules=failed_modules)
    if failed_modules and raise_on_failure:
        failures = "; ".join(f"{name}: {error}" for name, error in sorted(failed_modules.items()))
        raise PluginModuleLoadError(f"Failed to load AgentFlow plugin extension modules: {failures}")
    return result


def load_configured_plugins(
    *,
    module_names: list[str] | tuple[str, ...] | None = None,
    provider_selection: PluginProviderSelection | None = None,
    registry: PluginRegistry = plugin_registry,
    raise_on_failure: bool | None = None,
) -> PluginLoadResult:
    """Register built-ins, import configured modules, and validate selected providers."""

    if module_names is None or provider_selection is None or raise_on_failure is None:
        from config import settings as config_settings

        if module_names is None:
            module_names = config_settings.AGENTFLOW_EXTENSION_MODULES
        if provider_selection is None:
            provider_selection = PluginProviderSelection(
                admin_auth_provider=config_settings.AGENTFLOW_ADMIN_AUTH_PROVIDER,
                runtime_auth_provider=config_settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER,
                scope_directory_provider=config_settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER,
                scope_resolver_provider=config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER,
                tenant_mapping_provider=config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER,
            )
        if raise_on_failure is None:
            raise_on_failure = config_settings.AGENTFLOW_STRICT_DISCOVERY

    register_default_providers(registry)
    result = import_plugin_modules(module_names, raise_on_failure=raise_on_failure)
    if result.failed_count:
        logger.warning(
            f"Failed to load {result.failed_count} AgentFlow plugin extension modules",
            data={"failed_modules": result.failed_modules},
        )
    registry.validate_provider_selection(provider_selection)
    extension_contribution_registry.validate_readiness()
    return result


__all__ = [
    "PluginLoadResult",
    "PluginModuleLoadError",
    "import_plugin_modules",
    "load_configured_plugins",
]
