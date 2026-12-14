"""Register extension descriptors before any installation callback runs."""

from framework.content_sources.registry import (
    DuplicateExtensionError,
    ExtensionLoadError,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
)
from framework.security.redaction import redact_text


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


__all__ = [
    "DuplicateExtensionError",
    "ExtensionLoadError",
    "ExtensionRegistry",
    "LoadedExtension",
    "extension_registry",
]
