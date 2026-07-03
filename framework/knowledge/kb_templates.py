"""Filesystem-authored knowledge-base templates.

Tenant-created KBs remain DB/API owned. These templates are for code-managed
defaults, demo seeds, and repeatable content packs. A template may also be a
pure recipe with dynamic bindings such as ``tenant.website_url``; those are
listed for tooling/UI but are not auto-synced until concrete tenant source
values are provided.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from framework.content_layout import validate_agent_names
from framework.content_paths import base_knowledge_base_roots, extension_knowledge_base_roots
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST_NAMES = ("KB.yaml", "KB.yml")


@dataclass(frozen=True, slots=True)
class KnowledgeBaseTemplate:
    """Declarative KB recipe loaded from ``knowledge_bases/<name>/KB.yaml``."""

    key: str
    manifest_path: Path
    name: str
    description: str
    agents: tuple[str, ...]
    id: str | None = None
    tenants: tuple[str, ...] = ()
    is_public: bool = True
    template_only: bool = False
    source: dict[str, Any] = field(default_factory=dict)
    defaults: dict[str, Any] = field(default_factory=dict)

    @property
    def source_type(self) -> str:
        source_type = self.source.get("type", "file")
        if not isinstance(source_type, str) or not source_type:
            raise TypeError(f"{self.manifest_path}: source.type must be a non-empty string")
        return source_type

    def applies_to_tenant(self, tenant_name: str) -> bool:
        return not self.tenants or tenant_name in self.tenants

    def to_system_kb_kwargs(
        self,
        tenant_name: str,
        *,
        url_bindings: dict[str, str | None] | None = None,
    ) -> dict[str, Any] | None:
        """Convert a concrete, code-managed template to ``system_kb`` kwargs.

        ``url_bindings`` resolves dynamic ``source.url_from`` references like
        ``tenant.website_url`` against per-tenant data. When a template has
        ``url_from`` set and the binding is unresolvable, ``None`` is returned
        — the KB simply doesn't sync until the tenant fills in the missing
        value (e.g. via Settings → Brand → Brand Assets).
        """
        if self.template_only or not self.id or not self.applies_to_tenant(tenant_name):
            return None

        source_path = _resolve_source_path(self)
        if source_path is None and self.source_type == "website":
            url_from = _optional_string(
                self.source.get("url_from"), field_name=f"{self.manifest_path}: source.url_from"
            )
            if url_from:
                resolved = (url_bindings or {}).get(url_from)
                if not resolved:
                    return None
                source_path = resolved
        config = _build_config(self, concrete_source_path=source_path)

        tags = _string_list(self.defaults.get("tags"), field_name=f"{self.key}.defaults.tags")
        icon = _optional_string(self.defaults.get("icon"), field_name=f"{self.key}.defaults.icon") or "circle-stack"
        icon_color = (
            _optional_string(self.defaults.get("icon_color"), field_name=f"{self.key}.defaults.icon_color") or "blue"
        )

        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "agents": list(self.agents),
            "is_public": self.is_public,
            "source_path": source_path,
            "tags": tags,
            "icon": icon,
            "icon_color": icon_color,
            **config,
        }


def default_kb_template_root() -> Path:
    return _PROJECT_ROOT / "knowledge_bases"


def scan_kb_template_root(root: Path, *, strict: bool = True) -> list[KnowledgeBaseTemplate]:
    """Load every non-underscore ``knowledge_bases/<name>/KB.yaml`` under ``root``."""
    templates: list[KnowledgeBaseTemplate] = []
    if not root.is_dir():
        return templates

    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        manifest = next((entry / name for name in _MANIFEST_NAMES if (entry / name).is_file()), None)
        if not manifest:
            if strict:
                raise ValueError(f"Missing KB.yaml in {entry}")
            continue
        try:
            templates.append(_load_manifest(entry.name, manifest))
        except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            if strict:
                raise
            logger.warning(
                f"Skipping invalid KB template at {entry}: {exc}",
                event="knowledge_base.discovery.invalid_template",
                data={"dir": str(entry), "error": str(exc)},
            )

    return templates


def load_kb_templates(*, strict: bool = False) -> list[KnowledgeBaseTemplate]:
    """Return base, framework, and extension content-pack templates.

    Base templates load before framework templates, so an installation can
    replace generic framework templates. Extension templates load last and are
    skipped on name collisions, matching the first-wins discovery semantics
    used by prompts, skills, and artifacts.
    """
    by_key: dict[str, KnowledgeBaseTemplate] = {}
    base_keys: set[str] = set()
    framework_keys: set[str] = set()

    for root in base_knowledge_base_roots():
        for template in scan_kb_template_root(root, strict=strict):
            if template.key in by_key:
                logger.warning(
                    f"Base KB template {template.key!r} at {root} shadows an earlier base template; "
                    "keeping the earlier version. Rename the template to include both.",
                    data={"name": template.key, "root": str(root), "layer": "base", "shadowed": "base"},
                )
                continue
            by_key[template.key] = template
            base_keys.add(template.key)

    for template in scan_kb_template_root(default_kb_template_root(), strict=strict):
        if template.key in by_key:
            logger.warning(
                f"Framework KB template {template.key!r} is replaced by base content; keeping the base version.",
                data={"name": template.key, "layer": "framework", "shadowed": "base"},
            )
            continue
        by_key[template.key] = template
        framework_keys.add(template.key)

    for root in extension_knowledge_base_roots():
        for template in scan_kb_template_root(root, strict=strict):
            if template.key in by_key:
                if template.key in base_keys:
                    source = "base KB template"
                    shadowed = "base"
                elif template.key in framework_keys:
                    source = "framework KB template"
                    shadowed = "framework"
                else:
                    source = "earlier extension KB template"
                    shadowed = "extension"
                logger.warning(
                    f"Extension KB template {template.key!r} at {root} shadows a {source}; "
                    "keeping the earlier version. Rename the extension template to include it.",
                    data={"name": template.key, "root": str(root), "layer": "extension", "shadowed": shadowed},
                )
                continue
            by_key[template.key] = template

    return list(by_key.values())


async def load_system_kb_template_kwargs(tenant_name: str) -> list[dict[str, Any]]:
    """Return ``system_kb`` kwargs for templates that should sync for a tenant.

    Resolves dynamic ``url_from`` bindings (e.g. ``tenant.website_url``) once
    per call against the current tenant's ``tenant_config`` row, then iterates
    every template. Templates whose binding is unresolvable are silently
    skipped — they re-appear automatically the next time bootstrap runs and
    the binding is set.
    """
    url_bindings = await _load_url_bindings()
    kwargs: list[dict[str, Any]] = []
    for template in load_kb_templates():
        converted = template.to_system_kb_kwargs(tenant_name, url_bindings=url_bindings)
        if converted is not None:
            kwargs.append(converted)
    return kwargs


async def _load_url_bindings() -> dict[str, str | None]:
    """Build the dynamic ``url_from`` binding map for the current tenant.

    Today only ``tenant.website_url`` is bound. Future bindings (e.g.
    per-tenant LinkedIn, doc-site URL) plug in here.
    """
    # Local import to avoid a tight coupling at module load — kb_templates
    # is imported eagerly during agent factory init, well before the
    # tenant_config_service module is loaded in the typical request path.
    from framework.services.tenant_config_service import get_brand_assets

    assets = await get_brand_assets()
    return {"tenant.website_url": assets.get("website_url")}


def _load_manifest(key: str, manifest: Path) -> KnowledgeBaseTemplate:
    with open(manifest, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{manifest} must contain a YAML mapping")
    if raw.get("schema_version") != 1:
        raise ValueError(f"{manifest}: schema_version must be 1")
    if raw.get("kind") != "knowledge_base_template":
        raise ValueError(f"{manifest}: kind must be 'knowledge_base_template'")

    source = raw.get("source", {})
    defaults = raw.get("defaults", {})
    if not isinstance(source, dict):
        raise TypeError(f"{manifest}: source must be a mapping")
    if not isinstance(defaults, dict):
        raise TypeError(f"{manifest}: defaults must be a mapping")
    raw_source_type = source.get("type", "file")
    if not isinstance(raw_source_type, str) or not raw_source_type:
        raise TypeError(f"{manifest}: source.type must be a non-empty string")
    if raw_source_type != raw_source_type.strip():
        raise ValueError(f"{manifest}: source.type cannot contain leading or trailing whitespace")
    source = {**source, "type": raw_source_type}

    agents = tuple(validate_agent_names(raw.get("agents"), field_name=f"{manifest}: agents"))
    tenants = tuple(_string_list(raw.get("tenants"), field_name=f"{key}.tenants"))

    name = _optional_string(raw.get("name"), field_name=f"{manifest}: name")
    if name is None:
        name = _optional_string(raw.get("title"), field_name=f"{manifest}: title") or key
    description = _required_string(raw.get("description"), field_name=f"{manifest}: description")

    return KnowledgeBaseTemplate(
        key=key,
        manifest_path=manifest,
        id=_optional_string(raw.get("id"), field_name=f"{manifest}: id"),
        name=name,
        description=description,
        agents=agents,
        tenants=tenants,
        is_public=_optional_bool(raw.get("is_public", True), field_name=f"{manifest}: is_public"),
        template_only=_optional_bool(raw.get("template_only", False), field_name=f"{manifest}: template_only"),
        source=source,
        defaults=defaults,
    )


def _build_config(template: KnowledgeBaseTemplate, *, concrete_source_path: str | None) -> dict[str, Any]:
    defaults = template.defaults
    chunking = _optional_mapping(defaults.get("chunking"), field_name=f"{template.manifest_path}: defaults.chunking")
    retrieval = _optional_mapping(defaults.get("retrieval"), field_name=f"{template.manifest_path}: defaults.retrieval")

    source_config = _optional_mapping(
        defaults.get("source_config"), field_name=f"{template.key}.defaults.source_config"
    )
    config: dict[str, Any] = {
        "source_type": template.source_type,
        "group": _optional_string(defaults.get("group"), field_name=f"{template.key}.defaults.group")
        or "Knowledge Bases",
        "chunk_size": chunking.get("chunk_size"),
        "overlap_percentage": chunking.get("overlap_percentage"),
        "chunking_strategy": chunking.get("strategy"),
        "reranker_model": retrieval.get("reranker_model"),
        "reranker_top_n": retrieval.get("reranker_top_n"),
        "source_config": source_config,
    }
    config = {key: value for key, value in config.items() if value is not None}

    if template.source_type == "website":
        crawl = _optional_mapping(template.source.get("crawl"), field_name=f"{template.manifest_path}: source.crawl")

        website_config = _optional_mapping(
            source_config.get("website"), field_name=f"{template.key}.defaults.source_config.website"
        )
        _copy_if_present(crawl, website_config, "max_depth", "max_crawl_depth")
        _copy_if_present(crawl, website_config, "max_pages", "max_crawl_pages")
        _copy_if_present(crawl, website_config, "delay_seconds", "crawl_delay")
        _copy_if_present(crawl, website_config, "include_patterns", "include_patterns")
        _copy_if_present(crawl, website_config, "exclude_patterns", "exclude_patterns")

        if url_from := _optional_string(
            template.source.get("url_from"), field_name=f"{template.manifest_path}: source.url_from"
        ):
            website_config["url_from"] = url_from
        if concrete_source_path:
            config["source_paths"] = [concrete_source_path]
        source_config["website"] = website_config
        config["source_config"] = source_config

    return config


def _resolve_source_path(template: KnowledgeBaseTemplate) -> str | None:
    if template.source_type == "website":
        return _optional_string(template.source.get("url"), field_name=f"{template.manifest_path}: source.url")

    raw_path = template.source.get("path")
    if raw_path is None:
        return None
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError(f"{template.manifest_path}: source.path must be a non-empty string")
    if raw_path != raw_path.strip():
        raise ValueError(f"{template.manifest_path}: source.path cannot contain leading or trailing whitespace")

    source_path = Path(raw_path)
    resolved = source_path if source_path.is_absolute() else (template.manifest_path.parent / source_path).resolve()
    try:
        return str(resolved.relative_to(_PROJECT_ROOT))
    except ValueError:
        return str(resolved)


def _copy_if_present(source: dict[str, Any], dest: dict[str, Any], source_key: str, dest_key: str) -> None:
    if source_key in source:
        dest[dest_key] = source[source_key]


def _string_list(value: Any, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raise TypeError(f"{field_name} must be a list of strings")
    if isinstance(value, list):
        strings: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise TypeError(f"{field_name}[{index}] must be a string")
            if not item:
                raise ValueError(f"{field_name}[{index}] cannot be blank")
            if item != item.strip():
                raise ValueError(f"{field_name}[{index}] cannot contain leading or trailing whitespace")
            if item in seen:
                raise ValueError(f"{field_name} contains duplicate value {item!r}")
            seen.add(item)
            strings.append(item)
        return strings
    raise TypeError(f"{field_name} must be a list of strings")


def _required_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} is required")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot contain leading or trailing whitespace")
    return value


def _optional_string(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} cannot be blank")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot contain leading or trailing whitespace")
    return value


def _optional_bool(value: Any, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field_name} must be a boolean")
    return value


def _optional_mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{field_name} must be a mapping")
    return dict(value)


__all__ = [
    "KnowledgeBaseTemplate",
    "default_kb_template_root",
    "load_kb_templates",
    "load_system_kb_template_kwargs",
    "scan_kb_template_root",
]
