"""Import, validate, and register configured AgentFlow extensions."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import importlib
from pathlib import Path
import re

from framework.extensions.contracts import (
    EXTENSION_API_VERSION,
    EXTENSION_EXPORT_NAME,
    SUPPORTED_EXTENSION_CONTENT_SUBDIRS,
    AgentFlowExtension,
)
from framework.extensions.contributions import extension_contribution_registry
from framework.extensions.registry import (
    DuplicateExtensionError,
    ExtensionLoadError,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
)
from framework.plugins.registry import PluginProviderSelection, PluginRegistry, plugin_registry
from framework.security.redaction import redact_text

_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_registration_in_progress: ContextVar[bool] = ContextVar("extension_registration_in_progress", default=False)


@dataclass(frozen=True, slots=True)
class ExtensionLoadResult:
    """Extensions loaded from explicitly configured modules."""

    loaded_extensions: tuple[LoadedExtension, ...]

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_extensions)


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


def _resolve_directory(module_name: str, field_path: str, path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.{field_path} must be an absolute path")
    resolved = path.resolve()
    if not resolved.exists():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.{field_path} does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.{field_path} is not a directory: {resolved}")
    return resolved


def _validate_content_root(module_name: str, descriptor: AgentFlowExtension) -> None:
    if descriptor.content_root is None:
        return
    resolved = _resolve_directory(module_name, "content_root", descriptor.content_root)
    if not any((resolved / subdir).is_dir() for subdir in SUPPORTED_EXTENSION_CONTENT_SUBDIRS):
        supported = ", ".join(SUPPORTED_EXTENSION_CONTENT_SUBDIRS)
        raise ValueError(
            f"{module_name}.{EXTENSION_EXPORT_NAME}.content_root contains no supported content "
            f"subdirectories ({supported}): {resolved}"
        )
    for question_set in descriptor.evaluation_question_sets:
        scenario_file = question_set.scenario_file.resolve()
        if not scenario_file.is_relative_to(resolved / "eval_question_sets"):
            raise ValueError(
                f"{module_name}.{EXTENSION_EXPORT_NAME}.evaluation_question_sets[{question_set.id!r}] "
                "must be under content_root/eval_question_sets"
            )
        if not scenario_file.is_file():
            raise ValueError(
                f"{module_name}.{EXTENSION_EXPORT_NAME}.evaluation_question_sets[{question_set.id!r}] "
                f"does not exist: {scenario_file}"
            )


def _load_descriptors(module_names: tuple[str, ...]) -> tuple[LoadedExtension, ...]:
    candidates: dict[str, LoadedExtension] = {}
    for module_name in module_names:
        try:
            module = importlib.import_module(module_name)
            descriptor = getattr(module, EXTENSION_EXPORT_NAME, None)
            if not isinstance(descriptor, AgentFlowExtension):
                raise TypeError(f"{module_name} must export {EXTENSION_EXPORT_NAME!r} as an AgentFlowExtension")
            if descriptor.api_version != EXTENSION_API_VERSION:
                raise ValueError(
                    f"extension {descriptor.id!r} uses api_version={descriptor.api_version}; "
                    f"this AgentFlow runtime supports api_version={EXTENSION_API_VERSION}"
                )
            other = candidates.get(descriptor.id)
            if other is not None:
                if other.descriptor is descriptor:
                    continue
                raise ValueError(f"extension id {descriptor.id!r} is also declared by {other.module_name!r}")
            _validate_content_root(module_name, descriptor)
            if descriptor.migrations is not None:
                _resolve_directory(module_name, "migrations.versions_root", descriptor.migrations.versions_root)
        except Exception as exc:  # noqa: BLE001 - importing customer code can raise arbitrary errors
            safe_error = redact_text(f"{type(exc).__name__}: {exc}")
            raise ExtensionLoadError(
                f"Failed to load AgentFlow extension module {module_name!r}: {safe_error}"
            ) from exc
        candidates[descriptor.id] = LoadedExtension(module_name=module_name, descriptor=descriptor)
    return tuple(candidates.values())


def discover_extensions(module_names: list[str] | tuple[str, ...]) -> ExtensionLoadResult:
    """Load and validate descriptors without invoking registration callbacks."""
    return ExtensionLoadResult(loaded_extensions=_load_descriptors(_normalize_module_names(module_names)))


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
        from config import settings as config_settings

        if module_names is None:
            from framework.first_party import configured_first_party_modules

            module_names = (*configured_first_party_modules(), *config_settings.AGENTFLOW_EXTENSION_MODULES)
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
    "discover_extensions",
    "load_configured_extensions",
    "load_extensions",
]
