"""Process-wide registry of explicitly loaded AgentFlow extensions."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
import threading

from agentflow_core.content_sources.descriptors import AgentFlowExtension
from agentflow_core.security.redaction import redact_text


@dataclass
class ExtensionReport:
    # Discovery may run several times before startup finishes.
    added: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    unused: set[str] = field(default_factory=set)
    missing_cache_context: bool = False
    core_warning: str | None = None
    replaced: set[str] = field(default_factory=set)

    def add(self, kind: str, name: str) -> None:
        self.added[kind].add(name)

    def duplicate(self, kind: str, name: str) -> None:
        self.unused.add(f"{kind} {name!r} already exists. Rename yours to use both.")

    def warnings(self, selected: Mapping[str, str]) -> Iterator[str]:
        """Advisories shared by startup and offline checks. These never affect exit status."""
        if self.missing_cache_context:
            yield "Scoped cache coverage requires a primary budget context provider. Reports will be unavailable."
        if self.core_warning is not None:
            yield self.core_warning
        providers = self.added.get("provider", set())
        for qualified in sorted(providers):
            kind, _, provider_id = qualified.partition("/")
            if kind in selected and f"{kind}/{selected[kind]}" not in providers:
                yield (
                    f"{kind} provider '{provider_id}' is inactive. "
                    f"Set AGENTFLOW_{kind.upper()}_PROVIDER={provider_id} to select it."
                )

    def summary(self, extension_id: str, version: str, selected: Mapping[str, str]) -> str:
        counts = [f"{len(items)} {kind}{'s' if len(items) != 1 else ''}" for kind, items in sorted(self.added.items())]
        lines = [f"Extension {extension_id} {version}", "  Added: " + (", ".join(counts) or "no counted contributions")]
        lines.extend(f"  Warning: {item}" for item in self.warnings(selected))
        lines.extend(f"  Replaced: {item}" for item in sorted(self.replaced))
        lines.extend(f"  Not used: {item}" for item in sorted(self.unused))
        return "\n".join(redact_text(line) for line in lines)


registering_report: ContextVar[ExtensionReport | None] = ContextVar("registering_report", default=None)


class PackagedViewError(ValueError):
    """A packaged view diagnostic with source location, safe to show to the author."""


class ExtensionLoadError(RuntimeError):
    """The configured extensions could not be composed in this process."""


class DuplicateExtensionError(RuntimeError):
    """Raised when two configured modules declare the same extension id."""


@dataclass(frozen=True, slots=True)
class LoadedExtension:
    """A validated extension and the module that declared it."""

    module_name: str
    descriptor: AgentFlowExtension
    report: ExtensionReport = field(default_factory=ExtensionReport, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ExtensionLoadResult:
    """Extensions loaded from explicitly configured modules."""

    loaded_extensions: tuple[LoadedExtension, ...]

    selected_providers: Mapping[str, str] = field(default_factory=dict, repr=False)

    def summaries(self) -> Iterator[tuple[str, bool]]:
        for loaded in self.loaded_extensions:
            descriptor = loaded.descriptor
            yield (
                loaded.report.summary(descriptor.id, descriptor.version, self.selected_providers),
                bool(loaded.report.unused),
            )

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_extensions)


class ExtensionRegistry:
    """Deterministic registry used by startup and content discovery."""

    def __init__(self) -> None:
        self._extensions: dict[str, LoadedExtension] = {}
        self._configured_result: ExtensionLoadResult | None = None
        self._lock = threading.RLock()
        self._registration_failure: str | None = None

    @contextmanager
    def _readable(self) -> Iterator[None]:
        with self._lock:
            if self._registration_failure is not None:
                raise ExtensionLoadError(self._registration_failure)
            yield

    @contextmanager
    def registering(self) -> Iterator[None]:
        # Callbacks can reenter discovery. Other threads must see a fully
        # registered composition or the same startup failure.
        with self._readable():
            try:
                yield
            except ExtensionLoadError as exc:
                # A callback can modify registries owned by third-party code.
                # Its partial effects cannot safely be rolled back or replayed.
                self._registration_failure = str(exc)
                raise

    def register(self, loaded: LoadedExtension) -> None:
        with self._readable():
            existing = self._extensions.get(loaded.descriptor.id)
            if existing is not None and existing.descriptor is loaded.descriptor:
                return
            if existing is not None:
                raise DuplicateExtensionError(
                    f"extension id {loaded.descriptor.id!r} is already declared by {existing.module_name!r}"
                )
            if loaded.descriptor.internal_proxy_available is not None and any(
                extension.descriptor.internal_proxy_available is not None for extension in self._extensions.values()
            ):
                raise DuplicateExtensionError("Only one extension can own internal proxy authentication")
            self._extensions[loaded.descriptor.id] = loaded

    def get(self, extension_id: str) -> LoadedExtension | None:
        with self._readable():
            return self._extensions.get(extension_id)

    def list(self) -> tuple[LoadedExtension, ...]:
        with self._readable():
            return tuple(self._extensions[key] for key in sorted(self._extensions))

    def content_roots(self) -> tuple[Path, ...]:
        return tuple(
            loaded.descriptor.content_root.resolve()
            for loaded in self.list()
            if loaded.descriptor.content_root is not None
        )

    def internal_proxy_available(self) -> bool:
        """Ask the installation that authenticates delegated internal requests."""
        for extension in self.list():
            check = extension.descriptor.internal_proxy_available
            if check is not None:
                available = check()
                if not isinstance(available, bool):
                    raise TypeError("internal_proxy_available must return a boolean")
                return available
        return False

    def uses_tenant_chat_settings(self) -> bool:
        """An installation opts into shared settings when any loaded extension requests it."""
        return any(loaded.descriptor.tenant_chat_settings for loaded in self.list())

    def configured_result(self) -> ExtensionLoadResult | None:
        """The completed composition of the process configuration, once it has run."""
        with self._readable():
            return self._configured_result

    def remember_configured_result(self, result: ExtensionLoadResult) -> None:
        with self._readable():
            self._configured_result = result

    def snapshot(self) -> Mapping[str, LoadedExtension]:
        with self._readable():
            return dict(self._extensions)

    def restore(self, snapshot: Mapping[str, LoadedExtension]) -> None:
        with self._lock:
            self._registration_failure = None
            self._extensions.clear()
            self._extensions.update(snapshot)
            self._configured_result = None


extension_registry = ExtensionRegistry()


def content_report(path: Path) -> ExtensionReport | None:
    """Attribute file discovery independently of the callback that triggered it."""
    for loaded in extension_registry.list():
        root = loaded.descriptor.content_root
        if root is not None and path.is_relative_to(root.resolve()):
            return loaded.report
    return None
