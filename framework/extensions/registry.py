"""Process-wide registry of explicitly loaded AgentFlow extensions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import TYPE_CHECKING

from framework.extensions.contracts import AgentFlowExtension

if TYPE_CHECKING:
    from framework.extensions.loader import ExtensionLoadResult


class DuplicateExtensionError(RuntimeError):
    """Raised when two configured modules declare the same extension id."""


@dataclass(frozen=True, slots=True)
class LoadedExtension:
    """A validated extension and the module that declared it."""

    module_name: str
    descriptor: AgentFlowExtension


class ExtensionRegistry:
    """Deterministic registry used by startup and content discovery."""

    def __init__(self) -> None:
        self._extensions: dict[str, LoadedExtension] = {}
        self._configured_result: ExtensionLoadResult | None = None
        self._lock = threading.RLock()

    def register(self, loaded: LoadedExtension) -> None:
        with self._lock:
            existing = self._extensions.get(loaded.descriptor.id)
            if existing == loaded:
                return
            if existing is not None:
                raise DuplicateExtensionError(
                    f"extension id {loaded.descriptor.id!r} is already declared by {existing.module_name!r}"
                )
            self._extensions[loaded.descriptor.id] = loaded

    def get(self, extension_id: str) -> LoadedExtension | None:
        with self._lock:
            return self._extensions.get(extension_id)

    def list(self) -> tuple[LoadedExtension, ...]:
        with self._lock:
            return tuple(self._extensions[key] for key in sorted(self._extensions))

    def content_roots(self) -> tuple[Path, ...]:
        return tuple(
            loaded.descriptor.content_root.resolve()
            for loaded in self.list()
            if loaded.descriptor.content_root is not None
        )

    def uses_tenant_chat_settings(self) -> bool:
        """An installation opts into shared settings when any loaded extension requests it."""
        return any(loaded.descriptor.tenant_chat_settings for loaded in self.list())

    def configured_result(self) -> ExtensionLoadResult | None:
        """The completed composition of the process configuration, once it has run."""
        with self._lock:
            return self._configured_result

    def remember_configured_result(self, result: ExtensionLoadResult) -> None:
        with self._lock:
            self._configured_result = result

    def snapshot(self) -> Mapping[str, LoadedExtension]:
        with self._lock:
            return dict(self._extensions)

    def restore(self, snapshot: Mapping[str, LoadedExtension]) -> None:
        with self._lock:
            self._extensions.clear()
            self._extensions.update(snapshot)
            self._configured_result = None


extension_registry = ExtensionRegistry()

__all__ = [
    "DuplicateExtensionError",
    "ExtensionRegistry",
    "LoadedExtension",
    "extension_registry",
]
