"""Read configured extension descriptors without running registration callbacks."""

from __future__ import annotations

import importlib
from pathlib import Path
import re

from agentflow_core.content_sources.descriptors import (
    EXTENSION_API_VERSION,
    EXTENSION_EXPORT_NAME,
    SUPPORTED_EXTENSION_CONTENT_SUBDIRS,
    AgentFlowExtension,
)
from agentflow_core.content_sources.registry import (
    ExtensionLoadError,
    ExtensionLoadResult,
    LoadedExtension,
)
from agentflow_core.security.redaction import redact_text

_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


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
            raise ValueError("AGENTFLOW_EXTENSION_MODULES entries must be module paths such as my_package.extension")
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
