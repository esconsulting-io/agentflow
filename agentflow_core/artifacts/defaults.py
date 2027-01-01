"""
Code-shipped artifact defaults — read at bootstrap time and upserted into each
tenant's ``artifacts`` table.

``_DEFAULTS`` is populated from base content roots, ``artifacts/<type>/ARTIFACT.py``
files at the repo root, and extension content roots, discovered by
``load_artifact_defaults()``. The ``@artifact`` decorator in
``framework.artifacts.specs`` populates ``_DEFAULTS`` (via ``register_default``)
and ``_SUMMARIZERS`` atomically for each file.

Tool-result-backed artifacts additionally invoke ``register_cached_tool``
from the same ``ARTIFACT.py`` — see ``framework.tools.result_summarizers``.
The artifact summarizer doubles as the tool-result cache summarizer, so the
preview dict the LLM sees on a cached call matches the artifact preview at
render time.

Each entry carries metadata + the ``summarizer_name`` key into the
``framework.artifacts.summarizers`` registry. Bootstrap also reads
``default_agents`` to populate the ``agent_artifacts`` junction.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import importlib.util
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Literal, get_args
import uuid

from pydantic import ValidationError

from agentflow_core._legacy_names import old_name
from agentflow_core.artifacts.a2mdx_contract import A2MdxLocation
from agentflow_core.artifacts.custom_renderer import CustomArtifactDefinition
from agentflow_core.content_layout import is_bytecode_only_directory
from agentflow_core.content_paths import content_sources
from agentflow_core.content_sources import ContentLayer, ContentSource, validate_extension_collision
from agentflow_core.content_sources.registry import PackagedViewError, content_report, extension_registry
from agentflow_core.core_paths import BUNDLED_ROOT
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.security.redaction import redact_text

if TYPE_CHECKING:
    from pydantic import JsonValue

    from agentflow_core.artifacts.authored_content import AuthoredArtifactContent
    from agentflow_core.artifacts.catalog import Artifact
    from agentflow_core.database.base import ArtifactData

logger = get_logger()

# Stable namespace so the same artifact name always maps to the same UUID
# across processes and tenants.
_ARTIFACT_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000002")


def artifact_id_for(name: str) -> str:
    """Deterministic UUID for a framework-shipped artifact, keyed on name."""
    return str(uuid.uuid5(_ARTIFACT_ID_NAMESPACE, name))


@dataclass(slots=True, frozen=True)
class ProgressPhrase:
    """One declarative ``(phase, status)`` rendered as inline status copy.

    Used everywhere a long-running surface (artifact, tool, or sub-agent)
    wants to cycle through a tuple of human-readable status lines while the
    work is in flight. The renderer reads ``status`` as the ``status_label``
    in the conversation event stream.
    """

    phase: str
    status: str


ProgressPhraseInput = ProgressPhrase | tuple[str, str]


def normalize_progress_phrases(
    raw: Iterable[ProgressPhraseInput] | None, *, owner_label: str
) -> tuple[ProgressPhrase, ...]:
    """Build ``tuple[ProgressPhrase, ...]`` from a decorator ``progress_updates`` value.

    Entries are ``ProgressPhrase`` instances or exact ``(phase, status)`` string pairs. Shared by ``@artifact``,
    ``@tool``, and ``@sub_agent`` so the three surfaces present one author-facing shape with one validation path.
    ``owner_label`` prefixes the raised error so a malformed entry points back at the decorator that loaded it.
    """
    if not raw:
        return ()
    phrases: list[ProgressPhrase] = []
    for entry in raw:
        if isinstance(entry, ProgressPhrase):
            phrase = entry
        elif isinstance(entry, tuple) and len(entry) == 2 and all(isinstance(part, str) for part in entry):
            phrase = ProgressPhrase(phase=entry[0], status=entry[1])
        else:
            raise TypeError(
                f"{owner_label} progress_updates entries must be ProgressPhrase or (phase, status) strings; "
                f"got {entry!r}"
            )
        if not isinstance(phrase.phase, str) or not isinstance(phrase.status, str):
            raise TypeError(f"{owner_label} progress_updates entries require string phase and status.")
        if not phrase.phase or not phrase.status:
            raise ValueError(f"{owner_label} progress_updates entries require non-empty phase and status.")
        phrases.append(phrase)
    return tuple(phrases)


ArtifactAutoOpen = Literal["never", "on_start", "on_progress", "on_output", "on_complete"]
ArtifactExportFormat = Literal["csv", "docx", "html", "mp3", "pdf", "xlsx"]
ArtifactBackendActionMethod = Literal["DELETE", "GET", "PATCH", "POST", "PUT"]
ArtifactCacheRefNormalizer = Callable[[Any], Any]


@dataclass(slots=True, frozen=True)
class ArtifactBackendActionRoute:
    """Client-facing route metadata owned by one backend artifact action."""

    method: ArtifactBackendActionMethod
    path: str

    def __post_init__(self) -> None:
        if self.method not in get_args(ArtifactBackendActionMethod):
            raise ValueError(f"Unsupported artifact backend action method: {self.method!r}")
        if not isinstance(self.path, str) or not self.path.startswith("/artifacts/{artifact_id}/"):
            raise ValueError("Artifact backend action paths must start with '/artifacts/{artifact_id}/'")


ArtifactContentPreparer = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
AuthoredContentPreparer = Callable[
    [dict[str, Any], dict[str, Any] | None, "AuthoredArtifactContent"], Awaitable[dict[str, Any]]
]
ArtifactAfterCreate = Callable[["ArtifactData"], Awaitable[None]]


@dataclass(slots=True, frozen=True)
class EditableContentView:
    """The agent's editable projection of saved content and the map of an edit back onto it.

    ``project(content)`` returns the view ``read_artifact`` / ``update_artifact`` expose;
    ``restore(saved, edited)`` returns the content to save for an edit of that view.
    """

    project: Callable[[dict[str, Any]], dict[str, Any]]
    restore: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]


@dataclass(slots=True, frozen=True)
class ArtifactViewDefinition:
    """View-controllable components of one saved artifact.

    ``definition`` is the text whose hash binds a registered viewer target. ``maps`` maps component ids to
    ``(title, markers)``; ``visuals`` maps component ids to ``(kind, title)``. ``map_content`` is the full map
    document when the saved artifact is itself a layered map whose whole state a viewer may set.
    """

    definition: str
    maps: dict[str, tuple[str, list[dict[str, Any]]]]
    visuals: dict[str, tuple[str, str]]
    map_content: dict[str, Any] | None = None


ArtifactViewDefiner = Callable[[dict[str, Any]], ArtifactViewDefinition | None]


@dataclass(slots=True)
class ArtifactDefault:
    name: str
    description: str
    body: str  # the teaching prompt
    label: str
    icon: str
    _content_source: ContentSource | None = field(default=None, init=False, repr=False, compare=False)
    default_status: str = "Draft"
    in_progress_status: str = ""
    # Ordered dict of state-flag → timestamp-field-name (or None). Resolution
    # semantics (see ``framework.artifacts.catalog.derive_status``): when the
    # runtime state dict has multiple flags truthy, the LATER-declared action
    # wins. Declare entries in order of increasing priority — e.g. a draft
    # that can be either ``sent`` or ``deleted`` should declare ``deleted``
    # last so deletion masks a prior send.
    actions: dict[str, str | None] = field(default_factory=dict)
    requires_review: bool = False
    review_resolves_on: tuple[str, ...] = field(default_factory=tuple)
    supports_streaming: bool = True
    display_mode: str = "panel"
    auto_open: ArtifactAutoOpen = "on_complete"
    stream_progress: bool = False
    stream_result: bool = True
    progress_updates: tuple[ProgressPhrase, ...] = field(default_factory=tuple)
    progress_update_interval_bytes: int = 1600
    summarizer_name: str | None = None
    default_agents: list[str] = field(default_factory=list)
    backend_actions: tuple[str, ...] = field(default_factory=tuple)
    backend_action_routes: dict[str, ArtifactBackendActionRoute] = field(default_factory=dict)
    server_managed_state_keys: frozenset[str] = field(default_factory=frozenset)
    server_managed_content_keys: frozenset[str] = field(default_factory=frozenset)
    derived_content_keys: frozenset[str] = field(default_factory=frozenset)
    content_preparer: ArtifactContentPreparer | None = None
    # Async preparation of model-authored content (streamed tags, update_artifact) before
    # persistence validation: ``(content, previous, author)`` where ``author`` is the per-stream author.
    authored_content_preparer: AuthoredContentPreparer | None = None
    # Server work started in the background once an artifact created with its content is committed. The artifact
    # is saved with ``stream_status="executing"`` and the hook owns every later state, including the terminal one.
    after_create: ArtifactAfterCreate | None = None
    # Authored ``attachments`` are validated, ``art_id`` entries materialized and uploads enriched.
    accepts_attachments: bool = False
    # A streamed draft is previewable (and completed if its closing tag never arrives) once any one group of
    # these fields is all non-blank.
    stream_preview_requires: tuple[tuple[str, ...], ...] = ()
    # Author feedback when the tag body does not parse; replaces the generic parse failure message.
    parse_error_message: str | None = None
    editable_content_view: EditableContentView | None = None
    view_definition: ArtifactViewDefiner | None = None
    llm_authored: bool = True
    export_formats: frozenset[ArtifactExportFormat] = field(default_factory=frozenset)
    default_export_format: ArtifactExportFormat | None = None
    required_tools: tuple[str, ...] = ()
    required_skills: tuple[str, ...] = ()
    authoring_skill: str | None = None
    # Synchronous, artifact-owned transform from a cached tool result into the
    # artifact's canonical content shape. Cache lookup remains middleware-owned.
    cache_ref_normalizer: ArtifactCacheRefNormalizer | None = None
    # Cached tools whose results a ``ref="cr_..."`` tag of this type may expand.
    cache_ref_sources: frozenset[str] = field(default_factory=frozenset)
    # XML attributes explicitly declared as part of the artifact content
    # contract. Other tag attributes remain transport metadata.
    content_attributes: frozenset[str] = field(default_factory=frozenset)

    mdx_source: str | None = None
    example_data: dict[str, JsonValue] | None = None

    @property
    def id(self) -> str:
        return artifact_id_for(self.name)


# Populated by ``load_artifact_defaults()`` importing
# ``artifacts/<type>/ARTIFACT.py`` files — each triggers the ``@artifact``
# decorator in ``framework.artifacts.specs``. Keyed by name for O(1) dedup
# and lookup.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact and default discovery at startup
_DEFAULTS: dict[str, ArtifactDefault] = {}


class _ArtifactDiscovery:
    """The content roots the last full discovery scanned; a changed root set triggers one rediscovery."""

    __slots__ = ("roots",)

    def __init__(self) -> None:
        self.roots: tuple[tuple[Path, str], ...] | None = None


_discovery = _ArtifactDiscovery()


def default_artifacts_root() -> Path:
    """Repo-root ``artifacts/`` directory scanned for ``<type>/ARTIFACT.py`` files."""
    return BUNDLED_ROOT / "artifacts"


discovering_artifact_name: ContextVar[str | None] = ContextVar("discovering_artifact_name", default=None)


def _artifact_module_name(name: str) -> str:
    return f"agentflow_core.artifacts._discovered.{name}"


def _artifact_module_loaded_from(name: str, path: Path) -> bool:
    module = sys.modules.get(_artifact_module_name(name))
    if module is None:
        return False
    spec = getattr(module, "__spec__", None)
    origin = getattr(spec, "origin", None) or getattr(module, "__file__", None)
    if origin is None:
        return False
    # The same spelling is the same file; resolving symlinks costs a stat per path component on every scan.
    return origin == str(path) or Path(origin).resolve() == path.resolve()


def _import_artifact_module(name: str, path: Path) -> None:
    """Import one ``ARTIFACT.py`` so its ``@artifact`` side-effect fires.

    Uses a stable ``agentflow_core.artifacts._discovered.<type>`` module name so
    sys.modules caches the import; subsequent scans short-circuit and do not
    re-fire the decorator.
    """
    module_name = _artifact_module_name(name)
    legacy = old_name(module_name)
    # Older extensions evict the legacy cache entry when resetting a registration.
    if module_name in sys.modules and legacy in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not build module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    # Synthetic modules are read directly from sys.modules by older extensions.
    sys.modules[legacy] = module
    token = discovering_artifact_name.set(name)
    try:
        spec.loader.exec_module(module)
        if name not in _DEFAULTS:
            raise ValueError(f"Artifact folder {name!r} must declare @artifact(name={name!r}, ...).")
    except BaseException:
        # Roll back the sys.modules entry so a later retry can surface the
        # import error cleanly instead of silently short-circuiting.
        sys.modules.pop(module_name, None)
        sys.modules.pop(legacy, None)
        raise
    finally:
        discovering_artifact_name.reset(token)


def _artifact_discovery_roots() -> tuple[tuple[Path, ContentLayer], ...]:
    return tuple(
        (source.root, source.layer)
        for source in content_sources("artifacts", framework_root=default_artifacts_root())
        if source.root is not None
    )


def load_artifact_defaults(root: Path | None = None) -> list[ArtifactDefault]:
    """Return all artifact defaults available to the running process.

    When ``root`` is provided, scan only that directory — used by tests and
    callers who want a deterministic single-root walk.

    When ``root`` is ``None`` (the common path, e.g. tenant bootstrap), scan
    base content roots, then the framework root, then extension content roots.
    ``register_default`` uses setdefault, so the first artifact registered for
    a name wins: base content can replace a framework generic artifact, while
    extensions can only add new artifacts. An invalid entry raises.
    """

    if root is not None:
        scan_artifact_root(root)
        return list(_DEFAULTS.values())

    roots = _artifact_discovery_roots()
    for artifact_root, layer in roots:
        scan_artifact_root(artifact_root, layer=layer)
    _discovery.roots = roots
    return [
        replace(default, default_agents=list(policy.default_agents))
        if (policy := contributed_resources.resource_policy("artifact_type", default.name)) is not None
        else default
        for default in _DEFAULTS.values()
    ]


def get_artifact_defaults() -> tuple[ArtifactDefault, ...]:
    """Read registered runtime metadata, discovering a changed root set once."""
    if _artifact_discovery_roots() != _discovery.roots:
        load_artifact_defaults()
    return tuple(_DEFAULTS.values())


def get_artifact_default(name: str) -> ArtifactDefault | None:
    """Discover each configured root set once for lookups, including unknown tenant types.

    Explicit discovery still rescans. A changed base/extension root set is
    discovered on the next missing lookup.
    """
    if name not in _DEFAULTS and _artifact_discovery_roots() != _discovery.roots:
        load_artifact_defaults()
    return _DEFAULTS.get(name)


def get_artifact_runtime_config(spec: Artifact) -> dict[str, bool | str]:
    """Project a resolved tenant catalog row, applying any renderer-specific code hints."""
    renderer = get_artifact_default(spec.name)
    return {
        "auto_open": "never" if spec.display_mode == "inline" else renderer.auto_open if renderer else "on_complete",
        "stream_progress": bool(renderer and renderer.stream_progress),
        "stream_result": spec.supports_streaming and (renderer is None or renderer.stream_result),
    }


def artifact_server_managed_state_keys(name: str) -> frozenset[str]:
    """Return artifact-owned state keys that user edits may not overwrite."""
    default = get_artifact_default(name)
    return default.server_managed_state_keys if default else frozenset()


def artifact_server_managed_content_keys(name: str) -> frozenset[str]:
    """Return artifact-owned content keys that user edits may not overwrite."""
    default = get_artifact_default(name)
    return default.server_managed_content_keys if default else frozenset()


def artifact_read_only_content_keys(name: str) -> frozenset[str]:
    """Fields excluded from authored edits: immutable outputs and owner-recomputed values."""
    default = get_artifact_default(name)
    return default.server_managed_content_keys | default.derived_content_keys if default else frozenset()


def is_llm_authored_artifact_type(name: str) -> bool:
    """Whether the model may author this registered artifact type."""
    default = get_artifact_default(name)
    return default.llm_authored if default else True


KNOWN_ARTIFACT_FILES = frozenset({"ARTIFACT.py", "PROMPT.md", "README.md", "VIEW.a2mdx", "EXAMPLE.json"})


def _artifact_owner(directory: Path) -> str:
    root = directory.parent.parent.resolve()
    for loaded in extension_registry.list():
        descriptor = loaded.descriptor
        if descriptor.content_root is not None and descriptor.content_root.resolve() == root:
            return f"Extension {descriptor.id!r}, artifact {directory.name!r}"
    return f"Artifact {directory.name!r}"


def _read_view_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        line = exc.object[: exc.start].count(b"\n") + 1
        raise PackagedViewError(f"{_artifact_owner(path.parent)} {path}:{line}: expected UTF-8") from None
    except OSError as exc:
        raise PackagedViewError(f"{_artifact_owner(path.parent)} {path}: {exc.strerror}") from None


def _load_packaged_view(directory: Path) -> CustomArtifactDefinition | None:
    view = directory / "VIEW.a2mdx"
    example = directory / "EXAMPLE.json"
    has_view, has_example = view.exists(), example.exists()
    if not has_view and not has_example:
        return None
    if not has_view or not has_example:
        missing = example if has_view else view
        raise PackagedViewError(
            f"{_artifact_owner(directory)} needs both VIEW.a2mdx and EXAMPLE.json. Missing {missing}"
        )

    source = _read_view_file(view)
    try:
        data = json.loads(_read_view_file(example))
    except json.JSONDecodeError as exc:
        raise PackagedViewError(f"{_artifact_owner(directory)} {example}:{exc.lineno}: {exc.msg}") from None
    if not isinstance(data, dict):
        raise PackagedViewError(f"{_artifact_owner(directory)} {example}:1: expected a JSON object")

    location = A2MdxLocation()
    try:
        return CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": data}, context=location
        )
    except ValidationError as exc:
        message = redact_text(exc.errors(include_input=False)[0]["msg"])
        line = source.count("\n", 0, location.offset) + 1
        raise PackagedViewError(f"{_artifact_owner(directory)} {view}:{line} with {example.name}: {message}") from None


def scan_artifact_root(base: Path, *, layer: ContentLayer = "framework") -> None:
    """Walk ``<base>/<type>/ARTIFACT.py`` and fire each ``@artifact`` decorator.

    Underscore-prefixed folders are treated as templates and skipped. This
    only mutates ``_DEFAULTS`` + ``_SUMMARIZERS`` via the imports' side
    effects — callers read ``_DEFAULTS`` afterwards to get the current set.

    Emit a WARN for any folder whose name already exists in ``_DEFAULTS``
    before attempting the import. Without this, a later artifact that collides
    with an earlier one is silently dropped twice over: ``sys.modules``
    short-circuits ``_import_artifact_module`` (same canonical module name),
    and ``register_default`` uses setdefault if the import ever did run.

    A folder without ``ARTIFACT.py``, an import failure, or a folder whose
    ``@artifact`` name differs from the folder name raises.
    """
    if not base.is_dir():
        return
    report = content_report(base) if layer == "extension" else None
    for type_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        artifact_py = type_dir / "ARTIFACT.py"
        if not artifact_py.is_file():
            if is_bytecode_only_directory(type_dir):
                continue
            raise ValueError(f"Missing ARTIFACT.py in {type_dir}")
        if report is not None:
            try:
                for path in type_dir.iterdir():
                    if path.name.startswith(".") or path.name.endswith(".py") or path.name in KNOWN_ARTIFACT_FILES:
                        continue
                    if path.is_file():
                        report.unused.add(
                            f"Core does not use artifact file {type_dir.name!r}/{path.name!r}. "
                            "Check whether ARTIFACT.py reads it."
                        )
            except OSError:
                report.unused.add(f"Cannot inspect artifact {type_dir.name!r}. Check folder permissions.")
        if type_dir.name in _DEFAULTS:
            if _artifact_module_loaded_from(type_dir.name, artifact_py):
                continue
            validate_extension_collision(
                "artifact", type_dir.name, _DEFAULTS[type_dir.name]._content_source, ContentSource(layer, artifact_py)
            )
            if report is not None:
                report.duplicate("artifact", type_dir.name)
                continue
            # Collision with an earlier-scanned entry. ``register_default``
            # would setdefault away the new registration anyway; log loudly so
            # the content author can rename rather than silently dropping it.
            logger.warning(
                f"{layer.title()} artifact {type_dir.name!r} at {type_dir} shadows an existing "
                "registration; keeping the earlier one. Rename to include both versions.",
                event="artifact.discovery.shadowed",
                data={"name": type_dir.name, "root": str(base), "layer": layer},
            )
            continue
        view = _load_packaged_view(type_dir)
        _import_artifact_module(type_dir.name, artifact_py)
        if report is not None:
            report.add("artifact", type_dir.name)
        default = _DEFAULTS[type_dir.name]
        if view is not None:
            default.mdx_source = view.mdx.source
            default.example_data = view.example_data
            # The A2MDX renderer and catalog constraint require complete payloads.
            default.supports_streaming = False
        default._content_source = ContentSource(layer, artifact_py)


def register_default(default: ArtifactDefault) -> None:
    """Add a default at import time (used by the ``@artifact`` decorator via
    ``framework.artifacts.specs``). Skips if a default with the same name is
    already registered — the first registration wins."""
    _DEFAULTS.setdefault(default.name, default)


__all__ = [
    "ArtifactAutoOpen",
    "ArtifactBackendActionMethod",
    "ArtifactBackendActionRoute",
    "ArtifactCacheRefNormalizer",
    "ArtifactDefault",
    "ArtifactExportFormat",
    "ProgressPhrase",
    "artifact_id_for",
    "artifact_server_managed_content_keys",
    "artifact_server_managed_state_keys",
    "get_artifact_default",
    "get_artifact_runtime_config",
    "is_llm_authored_artifact_type",
    "load_artifact_defaults",
    "normalize_progress_phrases",
    "register_default",
]
