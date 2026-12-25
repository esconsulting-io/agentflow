"""Import, validate, and register configured AgentFlow extensions."""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
import inspect
import tomllib

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from agentflow_core.budget.contributions import get_budget_primary_context_provider
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.content_sources.discovery import _load_descriptors, _normalize_module_names
from agentflow_core.content_sources.registry import (
    DuplicateExtensionError,
    ExtensionLoadError,
    ExtensionLoadResult,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
    registering_report,
)
from agentflow_core.core_paths import REPO_ROOT
from agentflow_core.installation.contributions import extension_contribution_registry, registering_owner
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.registry import PluginProviderSelection, PluginRegistry, plugin_registry
from agentflow_core.security.redaction import redact_text

_CORE_PROJECT = REPO_ROOT / "pyproject.toml"


def _core_version() -> Version | None:
    try:
        return Version(version("agentflow-backend"))
    except (PackageNotFoundError, InvalidVersion, TypeError):
        # The Core image runs from source with --no-install-project.
        pass

    try:
        with _CORE_PROJECT.open("rb") as source:
            project = tomllib.load(source).get("project")
        if not isinstance(project, dict) or project.get("name") != "agentflow-backend":
            return None
        value = project.get("version")
        return Version(value) if isinstance(value, str) else None
    except (OSError, ValueError):
        return None


def _check_core_version(extension_id: str, requirement: str) -> str | None:
    installed = _core_version()
    if installed is None:
        detail = "installed version unknown"
    elif not SpecifierSet(requirement).contains(installed, prereleases=True):
        detail = f"running Core {installed}"
    else:
        return None
    warning = f"Extension {extension_id} requires Core {requirement}, {detail}"
    get_logger(__name__).warning(warning)
    return warning


def register_descriptors(candidates: tuple[LoadedExtension, ...], registry: ExtensionRegistry) -> list[LoadedExtension]:
    # Every descriptor is registered before any callback runs, so callbacks and
    # reentrant loads observe the complete set of content roots.
    pending: list[LoadedExtension] = []
    for loaded in candidates:
        if registry.get(loaded.descriptor.id) is None:
            pending.append(loaded)
        try:
            registry.register(loaded)
        except DuplicateExtensionError as exc:
            raise ExtensionLoadError(f"Failed to load AgentFlow extensions: {redact_text(str(exc))}") from exc

    return pending


def load_extensions(
    module_names: list[str] | tuple[str, ...],
    *,
    registry: ExtensionRegistry = extension_registry,
) -> ExtensionLoadResult:
    """Load descriptors, then explicitly register each extension once; any failure raises."""
    candidates = _load_descriptors(_normalize_module_names(module_names))

    with registry.registering():
        return _register_extensions(candidates, registry)


def _register_extensions(candidates: tuple[LoadedExtension, ...], registry: ExtensionRegistry) -> ExtensionLoadResult:
    pending = register_descriptors(candidates, registry)
    # Repeat loads must see the reports from the original registration callbacks.
    candidates = tuple(registry.get(item.descriptor.id) or item for item in candidates)
    for loaded in pending:
        if loaded.descriptor.requires_core is not None:
            loaded.report.core_warning = _check_core_version(loaded.descriptor.id, loaded.descriptor.requires_core)
        setup = loaded.descriptor.setup
        register = loaded.descriptor.register
        if setup is None and register is None:
            continue
        owner_token = registering_owner.set(loaded.descriptor.id)
        report_token = registering_report.set(loaded.report)
        try:
            if setup is not None:
                # Only setup loads the host facade. Discovery and migration imports stay lightweight.
                result = setup(import_module("agentflow_core.extensions").AgentFlowAPI())
                if inspect.iscoroutine(result):
                    result.close()
                if result is not None:
                    raise TypeError("extension setup callbacks must be synchronous and return None")
            elif register is not None and register() is not None:
                raise TypeError("extension register callbacks must return None")
        except Exception as exc:  # noqa: BLE001 - customer registration can raise arbitrary errors
            safe_error = redact_text(f"{type(exc).__name__}: {exc}")
            raise ExtensionLoadError(
                f"Failed to register AgentFlow extension {loaded.descriptor.id!r} "
                f"from {loaded.module_name!r}: {safe_error}"
            ) from exc
        finally:
            registering_owner.reset(owner_token)
            registering_report.reset(report_token)

    # Import-time consumers can reenter discovery while a callback is still
    # contributing providers and policies. The outer load validates the composition.
    if registering_report.get():
        return ExtensionLoadResult(loaded_extensions=candidates)

    try:
        extension_contribution_registry.validate_platform_model_policies()
    except Exception as exc:  # noqa: BLE001 - composed extension validation must fail startup
        safe_error = redact_text(f"{type(exc).__name__}: {exc}")
        raise ExtensionLoadError(
            f"Failed to validate composed AgentFlow extension model policies: {safe_error}"
        ) from exc

    return ExtensionLoadResult(loaded_extensions=candidates)


def load_configured_extensions(
    *,
    module_names: list[str] | tuple[str, ...] | None = None,
    provider_selection: PluginProviderSelection | None = None,
    registry: ExtensionRegistry = extension_registry,
    provider_registry: PluginRegistry = plugin_registry,
) -> ExtensionLoadResult:
    """Compose configured extensions and validate the resulting provider selection; a failing extension raises.

    Without arguments this composes the process configuration once: later calls return the
    first result until the extension registry is restored. Explicit arguments always compose.
    """
    configured = (
        module_names is None
        and provider_selection is None
        and registry is extension_registry
        and provider_registry is plugin_registry
    )
    if configured:
        composed = registry.configured_result()
        if composed is not None:
            return composed

    if module_names is None or provider_selection is None:
        if module_names is None:
            module_names = (
                *config_settings.AGENTFLOW_FIRST_PARTY_MODULES,
                *config_settings.AGENTFLOW_EXTENSION_MODULES,
            )
        if provider_selection is None:
            provider_selection = PluginProviderSelection(
                admin_auth_provider=config_settings.AGENTFLOW_ADMIN_AUTH_PROVIDER,
                machine_auth_provider=config_settings.AGENTFLOW_MACHINE_AUTH_PROVIDER,
                runtime_auth_provider=config_settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER,
                scope_directory_provider=config_settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER,
                scope_resolver_provider=config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER,
                tenant_mapping_provider=config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER,
            )

    result = load_extensions(module_names, registry=registry)
    if not registering_report.get():
        provider_registry.validate_provider_selection(provider_selection)
        extension_contribution_registry.validate_readiness()
        for loaded in result.loaded_extensions:
            if loaded.report.added.get("scoped cache declaration"):
                loaded.report.missing_cache_context = get_budget_primary_context_provider() is None
        # Selection belongs to this composition. Repeated loads share the original registration reports.
        result = ExtensionLoadResult(
            result.loaded_extensions,
            selected_providers={
                "admin_auth": provider_selection.admin_auth_provider,
                "machine_auth": provider_selection.machine_auth_provider,
                "runtime_auth": provider_selection.runtime_auth_provider,
                "scope_directory": provider_selection.scope_directory_provider,
                "scope_resolver": provider_selection.scope_resolver_provider,
                "tenant_mapping": provider_selection.tenant_mapping_provider,
            },
        )
        if configured:
            registry.remember_configured_result(result)
    return result


__all__ = [
    "ExtensionLoadError",
    "ExtensionLoadResult",
    "load_configured_extensions",
    "load_extensions",
]
