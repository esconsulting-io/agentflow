from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import importlib.util
from pathlib import Path
import sys
from typing import Any

from agentflow_core.content_paths import content_sources
from agentflow_core.content_sources import ContentLayer, ContentSource, validate_extension_collision
from agentflow_core.content_sources.registry import content_report
from agentflow_core.mentions import providers
from agentflow_core.mentions.models import MentionDefinition, MentionTrigger
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()
_current_definition_source: ContextVar[ContentSource | None] = ContextVar("mention_definition_source", default=None)


@dataclass(slots=True)
class MentionDiscoveryResult:
    loaded_modules: list[str] = field(default_factory=list)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_modules)


def system_mention_definition(
    *,
    key: str,
    label: str,
    trigger: MentionTrigger,
    provider_key: str,
    system: str,
    ref_type: str | None = None,
    icon: str,
    icon_color: str = "gray",
    description: str = "",
    source_config: dict[str, Any] | None = None,
    drawer: dict[str, Any] | None = None,
    display: dict[str, Any] | None = None,
    hover: dict[str, Any] | None = None,
) -> MentionDefinition:
    """Build a developer-owned system mention definition."""
    return MentionDefinition(
        id=f"system:{key}",
        key=key,
        label=label,
        description=description,
        trigger=trigger,
        icon=icon,
        icon_color=icon_color,
        provider_key=provider_key,
        source_config={} if source_config is None else source_config,
        ref_config={"system": system, "type": key if ref_type is None else ref_type},
        drawer_config={} if drawer is None else drawer,
        display_config={} if display is None else display,
        hover_config={} if hover is None else hover,
        is_system=True,
        available=True,
    )


def mention_display_config(
    *,
    section_label: str,
    badge_style: str,
    badge_class: str,
    option_class: str,
) -> dict[str, Any]:
    return {
        "section_label": section_label,
        "badge_style": badge_style,
        "badge_class": badge_class,
        "option_class": option_class,
    }


CORE_MENTION_DEFINITIONS: tuple[MentionDefinition, ...] = (
    system_mention_definition(
        key="knowledge_base",
        label="Knowledge base",
        trigger="/",
        provider_key="knowledge_base",
        system="knowledge_base",
        icon="database",
        description="AgentFlow knowledge bases available to the current agent.",
        drawer={"kind": "metadata_panel", "panel": "retrieval"},
        display=mention_display_config(
            section_label="Knowledge bases",
            badge_style="knowledge-base",
            badge_class="kb-mention",
            option_class="mention-option--kb",
        ),
    ),
    system_mention_definition(
        key="file",
        label="File",
        trigger="/",
        provider_key="file",
        system="file",
        icon="description",
        description="Uploaded or selected files that can open in the file/document viewer.",
        drawer={"kind": "metadata_panel", "panel": "file", "auto_preview": True},
        display=mention_display_config(
            section_label="Files",
            badge_style="file",
            badge_class="file-mention",
            option_class="mention-option--file",
        ),
    ),
)

# allow[ASYNC-3/module-global-state:import-time-registry]: filled by mention discovery at startup
_DEFINITIONS: dict[str, MentionDefinition] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by mention discovery at startup
_DEFINITION_SOURCES: dict[str, tuple[str, str]] = {}


class _MentionDiscovery:
    """Whether startup discovery ran, its result, and read views over the registered definitions."""

    __slots__ = ("by_id", "by_key", "definitions", "discovered", "result")

    def __init__(self) -> None:
        self.discovered = False
        self.result = MentionDiscoveryResult()
        self.definitions: tuple[MentionDefinition, ...] = ()
        self.by_key: dict[str, MentionDefinition] = {}
        self.by_id: dict[str, MentionDefinition] = {}

    def refresh(self, registered: dict[str, MentionDefinition]) -> None:
        definitions = tuple(registered.values())
        self.definitions = definitions
        self.by_key = {definition.key: definition for definition in definitions}
        self.by_id = {definition.id: definition for definition in definitions}


_discovery = _MentionDiscovery()


@dataclass(frozen=True)
class MentionDefinitionSnapshot:
    """The registered mention definitions and where each came from."""

    definitions: dict[str, MentionDefinition] = field(default_factory=dict)
    sources: dict[str, tuple[str, str]] = field(default_factory=dict)


def snapshot_mention_definitions() -> MentionDefinitionSnapshot:
    """A copy of the definition registry, to hand back to ``restore_mention_definitions``."""
    return MentionDefinitionSnapshot(definitions=dict(_DEFINITIONS), sources=dict(_DEFINITION_SOURCES))


def restore_mention_definitions(snapshot: MentionDefinitionSnapshot) -> None:
    """Replace the definition registry with ``snapshot`` and refresh the read views."""
    _DEFINITIONS.clear()
    _DEFINITIONS.update(snapshot.definitions)
    _DEFINITION_SOURCES.clear()
    _DEFINITION_SOURCES.update(snapshot.sources)
    _refresh_caches()


def _refresh_caches() -> None:
    _discovery.refresh(_DEFINITIONS)


def register_mention_definition(
    definition: MentionDefinition,
    *,
    layer: str = "framework",
    source: str = "",
) -> bool:
    """Register one system mention definition using first-wins content semantics."""
    incoming_source = _current_definition_source.get()
    report = (
        content_report(incoming_source.root)
        if incoming_source and incoming_source.layer == "extension" and incoming_source.root
        else None
    )
    existing = _DEFINITIONS.get(definition.key)
    if existing is not None:
        if incoming_source is not None:
            validate_extension_collision("mention", definition.key, existing._content_source, incoming_source)
        if report is not None:
            report.duplicate("mention", definition.key)
            return False
        previous_layer, previous_source = _DEFINITION_SOURCES[definition.key]
        logger.warning(
            f"Mention definition {definition.key!r} from {source or layer} shadows "
            f"{previous_layer} definition from {previous_source}; keeping the earlier version.",
            event="mention.discovery.shadowed",
            data={
                "key": definition.key,
                "layer": layer,
                "source": source,
                "shadowed_layer": previous_layer,
                "shadowed_source": previous_source,
            },
        )
        return False
    if report is not None:
        report.add("mention", definition.key)
    definition._content_source = incoming_source
    _DEFINITIONS[definition.key] = definition
    _DEFINITION_SOURCES[definition.key] = (layer, source)
    _refresh_caches()
    return True


def register_mention_definitions(
    definitions: list[MentionDefinition] | tuple[MentionDefinition, ...],
    *,
    layer: str = "framework",
    source: str = "",
) -> None:
    for definition in definitions:
        register_mention_definition(definition, layer=layer, source=source)


def load_mention_definitions() -> MentionDiscoveryResult:
    """Load mention definitions from base roots, core defaults, bundled content packs, and extensions."""
    if _discovery.discovered:
        return _discovery.result

    result = MentionDiscoveryResult()
    for source in content_sources("mentions", framework_root=None):
        if source.layer == "framework":
            register_mention_definitions(
                CORE_MENTION_DEFINITIONS, layer="framework", source="agentflow_core.mentions.defaults"
            )
        elif source.root is not None:
            _scan_mention_root(source.root, result, layer=source.layer)
    _validate_registered_provider_references()
    _discovery.discovered = True
    _discovery.result = result
    _refresh_caches()
    return result


def _validate_registered_provider_references() -> None:
    """Raise when a mention definition's required runtime provider is not registered."""
    missing_providers: dict[str, list[str]] = {}
    for definition in _DEFINITIONS.values():
        if providers.is_mention_provider_registered(definition.provider_key):
            continue
        missing_providers.setdefault(definition.provider_key, []).append(definition.key)
    if not missing_providers:
        return

    rendered = "; ".join(
        f"{provider_key}: {', '.join(sorted(mention_keys))}"
        for provider_key, mention_keys in sorted(missing_providers.items())
    )
    raise ValueError(f"Mention definitions reference unregistered required providers: {rendered}")


def get_builtin_mention_definitions() -> tuple[MentionDefinition, ...]:
    load_mention_definitions()
    return _discovery.definitions


def get_builtin_mention_by_key() -> dict[str, MentionDefinition]:
    load_mention_definitions()
    return _discovery.by_key


def get_builtin_mention_by_id() -> dict[str, MentionDefinition]:
    load_mention_definitions()
    return _discovery.by_id


def _scan_mention_root(root: Path, result: MentionDiscoveryResult, *, layer: ContentLayer = "framework") -> None:
    if not root.is_dir():
        return
    paths = sorted(path for path in root.glob("*.py") if not path.name.startswith("_"))
    for path in paths:
        _import_mention_module(path, result, source_layer=layer)


def _import_mention_module(
    path: Path, result: MentionDiscoveryResult, *, source_layer: ContentLayer = "framework"
) -> None:
    loaded_module = _loaded_module_for_path(path)
    if loaded_module is not None:
        result.loaded_modules.append(loaded_module)
        return
    module_name = _external_mention_module_name(path)
    if module_name in sys.modules:
        result.loaded_modules.append(str(path))
        return
    definitions_before = snapshot_mention_definitions()
    providers_before = providers.snapshot_mention_providers()
    token = _current_definition_source.set(ContentSource(source_layer, path))
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load mention module from {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        result.loaded_modules.append(str(path))
    except BaseException:
        sys.modules.pop(module_name, None)
        providers.restore_mention_providers(providers_before)
        restore_mention_definitions(definitions_before)
        raise
    finally:
        _current_definition_source.reset(token)


def _external_mention_module_name(path: Path) -> str:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"_external_mention_content.{digest}_{path.stem}"


def _loaded_module_for_path(path: Path) -> str | None:
    resolved = path.resolve()
    # Import hooks can mutate sys.modules while module origins are inspected.
    for module_name, module in list(sys.modules.items()):
        origin = getattr(getattr(module, "__spec__", None), "origin", None) or getattr(module, "__file__", None)
        if origin and Path(origin).resolve() == resolved:
            return module_name
    return None
