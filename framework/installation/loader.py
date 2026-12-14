"""Import, validate, and register configured AgentFlow extensions."""

from __future__ import annotations

from contextvars import ContextVar

from config.settings import settings as config_settings
from framework.content_sources.discovery import _load_descriptors, _normalize_module_names
from framework.content_sources.registry import (
    DuplicateExtensionError,
    ExtensionLoadError,
    ExtensionLoadResult,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
)
from framework.installation.contributions import extension_contribution_registry
from framework.plugins.registry import PluginProviderSelection, PluginRegistry, plugin_registry
from framework.security.redaction import redact_text

_registration_in_progress: ContextVar[bool] = ContextVar("extension_registration_in_progress", default=False)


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
    for loaded in pending:
        if loaded.descriptor.register is None:
            continue
        token = _registration_in_progress.set(True)
        try:
            result = loaded.descriptor.register()
            if result is not None:
                raise TypeError("extension register callbacks must return None")
        except Exception as exc:  # noqa: BLE001 - customer registration can raise arbitrary errors
            safe_error = redact_text(f"{type(exc).__name__}: {exc}")
            raise ExtensionLoadError(
                f"Failed to register AgentFlow extension {loaded.descriptor.id!r} "
                f"from {loaded.module_name!r}: {safe_error}"
            ) from exc
        finally:
            _registration_in_progress.reset(token)

    # Import-time consumers can reenter discovery while a callback is still
    # contributing providers and policies. The outer load validates the composition.
    if _registration_in_progress.get():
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
                runtime_auth_provider=config_settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER,
                scope_directory_provider=config_settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER,
                scope_resolver_provider=config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER,
                tenant_mapping_provider=config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER,
            )

    result = load_extensions(module_names, registry=registry)
    if not _registration_in_progress.get():
        provider_registry.validate_provider_selection(provider_selection)
        extension_contribution_registry.validate_readiness()
        if configured:
            registry.remember_configured_result(result)
    return result


__all__ = [
    "ExtensionLoadError",
    "ExtensionLoadResult",
    "load_configured_extensions",
    "load_extensions",
]
