"""Import, validate, and register configured AgentFlow extensions."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import importlib
import re

from framework.extensions.budget_context import restore_budget_contributions, snapshot_budget_contributions
from framework.extensions.contracts import (
    EXTENSION_API_VERSION,
    EXTENSION_EXPORT_NAME,
    SUPPORTED_EXTENSION_CONTENT_SUBDIRS,
    AgentFlowExtension,
)
from framework.extensions.contributions import extension_contribution_registry
from framework.extensions.eval_environments import eval_environment_registry
from framework.extensions.registry import ExtensionRegistry, LoadedExtension, extension_registry
from framework.knowledge.sources.public_fetch_policy import (
    restore_public_fetch_policies,
    snapshot_public_fetch_policies,
)
from framework.logging.enhanced_logger import get_logger
from framework.plugins.defaults import register_default_providers
from framework.plugins.registry import PluginProviderSelection, PluginRegistry, plugin_registry
from framework.security.redaction import redact_text

logger = get_logger()

_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_registration_in_progress: ContextVar[bool] = ContextVar("extension_registration_in_progress", default=False)


class ExtensionLoadError(RuntimeError):
    """Raised when one or more configured extensions cannot be loaded."""


@dataclass(frozen=True, slots=True)
class ExtensionLoadResult:
    """Summary of extensions loaded from explicitly configured modules."""

    loaded_extensions: tuple[LoadedExtension, ...] = ()
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_extensions)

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


def _validate_content_root(module_name: str, descriptor: AgentFlowExtension) -> None:
    content_root = descriptor.content_root
    if content_root is None:
        return
    if not content_root.is_absolute():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.content_root must be an absolute path")
    resolved = content_root.resolve()
    if not resolved.exists():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.content_root does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.content_root is not a directory: {resolved}")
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


def _validate_migrations_root(module_name: str, descriptor: AgentFlowExtension) -> None:
    migrations = descriptor.migrations
    if migrations is None:
        return
    versions_root = migrations.versions_root
    if not versions_root.is_absolute():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.migrations.versions_root must be an absolute path")
    resolved = versions_root.resolve()
    if not resolved.exists():
        raise ValueError(f"{module_name}.{EXTENSION_EXPORT_NAME}.migrations.versions_root does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(
            f"{module_name}.{EXTENSION_EXPORT_NAME}.migrations.versions_root is not a directory: {resolved}"
        )


def _load_descriptors(
    module_names: tuple[str, ...],
) -> tuple[list[LoadedExtension], dict[str, str]]:
    candidates: list[LoadedExtension] = []
    failures: dict[str, str] = {}
    ids: dict[str, str] = {}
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
            other_module = ids.get(descriptor.id)
            if other_module is not None:
                raise ValueError(f"extension id {descriptor.id!r} is also declared by {other_module!r}")
            _validate_content_root(module_name, descriptor)
            _validate_migrations_root(module_name, descriptor)
            ids[descriptor.id] = module_name
            candidates.append(LoadedExtension(module_name=module_name, descriptor=descriptor))
        except Exception as exc:  # noqa: BLE001 - importing customer code can raise arbitrary errors
            failures[module_name] = redact_text(f"{type(exc).__name__}: {exc}")
    return candidates, failures


def discover_extensions(
    module_names: list[str] | tuple[str, ...],
    *,
    raise_on_failure: bool = True,
) -> ExtensionLoadResult:
    """Load and validate descriptors without invoking registration callbacks."""
    candidates, failures = _load_descriptors(_normalize_module_names(module_names))
    if failures and raise_on_failure:
        details = "; ".join(f"{name}: {error}" for name, error in sorted(failures.items()))
        raise ExtensionLoadError(f"Failed to discover AgentFlow extensions: {details}")
    loaded = tuple(candidate for candidate in candidates if candidate.module_name not in failures)
    return ExtensionLoadResult(loaded_extensions=loaded, failed_modules=failures)


def load_extensions(
    module_names: list[str] | tuple[str, ...],
    *,
    registry: ExtensionRegistry = extension_registry,
    raise_on_failure: bool = True,
) -> ExtensionLoadResult:
    """Load descriptors, then explicitly register each extension once."""
    candidates, failures = _load_descriptors(_normalize_module_names(module_names))

    for loaded in candidates:
        existing = registry.get(loaded.descriptor.id)
        if existing is not None and existing == loaded:
            continue
        if existing is not None:
            failures[loaded.module_name] = redact_text(
                f"DuplicateExtensionError: extension id {loaded.descriptor.id!r} "
                f"is already declared by {existing.module_name!r}"
            )

    if failures and raise_on_failure:
        details = "; ".join(f"{name}: {error}" for name, error in sorted(failures.items()))
        raise ExtensionLoadError(f"Failed to load AgentFlow extensions: {details}")

    registry_snapshot = registry.snapshot()
    budget_contribution_snapshot = snapshot_budget_contributions()
    extension_contribution_snapshot = extension_contribution_registry.snapshot()
    eval_environment_snapshot = eval_environment_registry.snapshot()
    public_fetch_policy_snapshot = snapshot_public_fetch_policies()

    def restore_registration_state() -> None:
        registry.restore(registry_snapshot)
        restore_budget_contributions(budget_contribution_snapshot)
        extension_contribution_registry.restore(extension_contribution_snapshot)
        eval_environment_registry.restore(eval_environment_snapshot)
        restore_public_fetch_policies(public_fetch_policy_snapshot)

    pending_registration_ids: set[str] = set()
    for loaded in candidates:
        if loaded.module_name in failures:
            continue
        existing = registry.get(loaded.descriptor.id)
        if existing is None:
            registry.register(loaded)
            pending_registration_ids.add(loaded.descriptor.id)

    loaded_extensions: list[LoadedExtension] = []
    for loaded in candidates:
        if loaded.module_name in failures:
            continue
        existing = registry.get(loaded.descriptor.id)
        if loaded.descriptor.id not in pending_registration_ids:
            if existing is not None:
                loaded_extensions.append(existing)
            continue
        try:
            if loaded.descriptor.register is not None:
                token = _registration_in_progress.set(True)
                try:
                    result = loaded.descriptor.register()
                finally:
                    _registration_in_progress.reset(token)
                if result is not None:
                    raise TypeError("extension register callbacks must return None")
            loaded_extensions.append(loaded)
        except Exception as exc:  # noqa: BLE001 - customer registration can raise arbitrary errors
            restore_registration_state()
            failures[loaded.module_name] = redact_text(f"{type(exc).__name__}: {exc}")
            # Import/decorator side effects are not transactionally reversible,
            # so startup still must not continue.
            raise ExtensionLoadError(
                f"Failed to register AgentFlow extension {loaded.descriptor.id!r} "
                f"from {loaded.module_name!r}: {failures[loaded.module_name]}"
            ) from exc

    # Import-time consumers can reenter discovery while a callback is still
    # contributing providers and policies. The outer load validates the composition.
    if _registration_in_progress.get():
        return ExtensionLoadResult(loaded_extensions=tuple(loaded_extensions), failed_modules=failures)

    try:
        extension_contribution_registry.validate_platform_model_policies()
    except Exception as exc:  # noqa: BLE001 - composed extension validation must fail startup
        restore_registration_state()
        safe_error = redact_text(f"{type(exc).__name__}: {exc}")
        raise ExtensionLoadError(
            f"Failed to validate composed AgentFlow extension model policies: {safe_error}"
        ) from exc

    return ExtensionLoadResult(loaded_extensions=tuple(loaded_extensions), failed_modules=failures)


def load_configured_extensions(
    *,
    module_names: list[str] | tuple[str, ...] | None = None,
    provider_selection: PluginProviderSelection | None = None,
    registry: ExtensionRegistry = extension_registry,
    provider_registry: PluginRegistry = plugin_registry,
    raise_on_failure: bool | None = None,
) -> ExtensionLoadResult:
    """Compose configured extensions and validate the resulting provider selection."""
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

    register_default_providers(provider_registry)
    result = load_extensions(module_names, registry=registry, raise_on_failure=raise_on_failure)
    if result.failed_count:
        logger.warning(
            f"Failed to load {result.failed_count} AgentFlow extensions",
            data={"failed_modules": result.failed_modules},
        )
    if not _registration_in_progress.get():
        provider_registry.validate_provider_selection(provider_selection)
        extension_contribution_registry.validate_readiness()
    return result


__all__ = [
    "ExtensionLoadError",
    "ExtensionLoadResult",
    "discover_extensions",
    "load_configured_extensions",
    "load_extensions",
]
