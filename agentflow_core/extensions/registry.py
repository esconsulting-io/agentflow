"""Public extension descriptors and the installation registry."""

from agentflow_core.content_sources.registry import (
    DuplicateExtensionError,
    ExtensionLoadError,
    ExtensionRegistry,
    LoadedExtension,
    extension_registry,
)

__all__ = [
    "DuplicateExtensionError",
    "ExtensionLoadError",
    "ExtensionRegistry",
    "LoadedExtension",
    "extension_registry",
]
