from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib.util
from pathlib import Path
import sys
from typing import Any

from framework.content_paths import base_mention_roots, bundled_content_pack_mention_roots, extension_mention_roots
from framework.logging.enhanced_logger import get_logger
from framework.mentions.models import MentionDefinition, MentionTrigger

logger = get_logger()


@dataclass(slots=True)
class MentionDiscoveryResult:
    loaded_modules: list[str] = field(default_factory=list)
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def loaded_count(self) -> int:
        return len(self.loaded_modules)

    @property
    def failed_count(self) -> int:
        return len(self.failed_modules)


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
        is_enabled=True,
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

_DEFINITIONS: dict[str, MentionDefinition] = {}
_DEFINITION_SOURCES: dict[str, tuple[str, str]] = {}
_DISCOVERED = False
_LAST_DISCOVERY_RESULT = MentionDiscoveryResult()

BUILTIN_MENTION_DEFINITIONS: tuple[MentionDefinition, ...] = ()
BUILTIN_MENTION_BY_KEY: dict[str, MentionDefinition] = {}
BUILTIN_MENTION_BY_ID: dict[str, MentionDefinition] = {}


def _refresh_caches() -> None:
    global BUILTIN_MENTION_DEFINITIONS, BUILTIN_MENTION_BY_KEY, BUILTIN_MENTION_BY_ID
    definitions = tuple(_DEFINITIONS.values())
    BUILTIN_MENTION_DEFINITIONS = definitions
    BUILTIN_MENTION_BY_KEY = {definition.key: definition for definition in definitions}
    BUILTIN_MENTION_BY_ID = {definition.id: definition for definition in definitions}


def register_mention_definition(
    definition: MentionDefinition,
    *,
    layer: str = "framework",
    source: str = "",
) -> bool:
    """Register one system mention definition using first-wins content semantics."""
    existing = _DEFINITIONS.get(definition.key)
    if existing is not None:
        previous_layer, previous_source = _DEFINITION_SOURCES.get(definition.key, ("unknown", "unknown"))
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


def load_mention_definitions(*, strict: bool = False) -> MentionDiscoveryResult:
    """Load mention definitions from base roots, core defaults, bundled content packs, and extensions."""
    global _DISCOVERED, _LAST_DISCOVERY_RESULT
    if _DISCOVERED:
        return _LAST_DISCOVERY_RESULT

    result = MentionDiscoveryResult()
    for root in base_mention_roots():
        _scan_mention_root(root, result, strict=strict, layer="base")
    register_mention_definitions(CORE_MENTION_DEFINITIONS, layer="framework", source="framework.mentions.defaults")
    for root in bundled_content_pack_mention_roots():
        _scan_mention_root(root, result, strict=strict, layer=root.parent.name)
    for root in extension_mention_roots():
        _scan_mention_root(root, result, strict=strict, layer="extension")
    _validate_registered_provider_references(strict=strict)
    _DISCOVERED = True
    _LAST_DISCOVERY_RESULT = result
    _refresh_caches()
    return result


def _validate_registered_provider_references(*, strict: bool) -> None:
    """Report mention definitions whose required runtime provider is absent."""
    from framework.mentions.providers import is_mention_provider_registered

    missing_providers: dict[str, list[str]] = {}
    for definition in _DEFINITIONS.values():
        if is_mention_provider_registered(definition.provider_key):
            continue
        missing_providers.setdefault(definition.provider_key, []).append(definition.key)
    if not missing_providers:
        return

    rendered = "; ".join(
        f"{provider_key}: {', '.join(sorted(mention_keys))}"
        for provider_key, mention_keys in sorted(missing_providers.items())
    )
    message = f"Mention definitions reference unregistered required providers: {rendered}"
    if strict:
        raise ValueError(message)
    logger.warning(
        message,
        event="mention.discovery.provider_missing",
        data={"missing_providers": missing_providers},
    )


def get_builtin_mention_definitions() -> tuple[MentionDefinition, ...]:
    load_mention_definitions()
    return BUILTIN_MENTION_DEFINITIONS


def get_builtin_mention_by_key() -> dict[str, MentionDefinition]:
    load_mention_definitions()
    return BUILTIN_MENTION_BY_KEY


def get_builtin_mention_by_id() -> dict[str, MentionDefinition]:
    load_mention_definitions()
    return BUILTIN_MENTION_BY_ID


def _scan_mention_root(root: Path, result: MentionDiscoveryResult, *, strict: bool, layer: str) -> None:
    if not root.is_dir():
        return
    paths = sorted(path for path in root.glob("*.py") if not path.name.startswith("_"))
    for path in paths:
        _import_mention_module(path, result, strict=strict, layer=layer)


def _import_mention_module(path: Path, result: MentionDiscoveryResult, *, strict: bool, layer: str) -> None:
    loaded_module = _loaded_module_for_path(path)
    if loaded_module is not None:
        result.loaded_modules.append(loaded_module)
        return
    module_name = _external_mention_module_name(path)
    if module_name in sys.modules:
        result.loaded_modules.append(str(path))
        return
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load mention module from {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        result.loaded_modules.append(str(path))
    except Exception as exc:  # noqa: BLE001 - import-time failures can be arbitrary
        sys.modules.pop(module_name, None)
        result.failed_modules[str(path)] = f"{type(exc).__name__}: {exc}"
        if strict:
            raise
        logger.warning(
            f"Skipping invalid mention content module at {path}: {exc}",
            event="mention.discovery.import_failed",
            data={"path": str(path), "layer": layer},
        )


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
