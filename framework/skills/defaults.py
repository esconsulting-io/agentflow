"""
Code-shipped skill defaults — read at bootstrap time and upserted into each
tenant's ``skills`` + ``skill_files`` tables.

Authoring lives in ``skills/<name>/SKILL.md`` (frontmatter + body) under base
content roots, the repo root, or extension content roots, with optional support
files alongside. The folder name is the canonical skill identifier —
frontmatter carries description, optional agent targeting, optional tags, and
an optional exact environment gate. Numeric prefixes (``10-foo``) are stripped
from the name the same way prompts handle ordering.

A skill folder may instead use ``SKILL.md.j2`` (and ``.md.j2`` support files)
to declare a Jinja-templated skill whose body is rendered per-tenant at
bootstrap with structured data (e.g. the brand skill's ``brand_profile``).
The loader treats templated skills as raw strings, strips ``.j2`` from file
paths so consumers see canonical filenames, and flags the SkillDefault with
``is_templated=True``. Rendering happens in the bootstrap layer, not here.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, replace
import functools
import gzip
import os
from pathlib import Path
import uuid

from pydantic import JsonValue

import config.settings as config_settings
from framework.content_layout import split_order_prefix
from framework.content_paths import base_skill_roots, extension_skill_roots
from framework.extensions.contributions import extension_contribution_registry
from framework.logging.enhanced_logger import get_logger
from framework.skills.document import ignored_skill_frontmatter_fields, parse_skill_document

logger = get_logger()

GZIP_SUPPORT_FILE_SUFFIX = ".gz"
BASE64_GZIP_SUPPORT_FILE_SUFFIX = ".gz.b64"

# Stable namespace so the same skill name always maps to the same UUID
# across processes and tenants.
_SKILL_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000001")

# Independent skills preselected by creation UIs. Canvas, podcast, planning,
# report and goal skills are derived from the tools/artifacts/runs that need
# them through the resource dependency graph, so they are not listed here.
DEFAULT_NEW_AGENT_SKILL_NAMES: tuple[str, ...] = (
    "brand",
    "rich-ui",
)


def skill_id_for(name: str) -> str:
    """Deterministic UUID for a framework-shipped skill, keyed on name."""
    return str(uuid.uuid5(_SKILL_ID_NAMESPACE, name))


@dataclass(frozen=True, slots=True)
class SkillDefault:
    id: str
    name: str
    description: str
    body: str
    default_agents: tuple[str, ...]  # agent class names that should auto-receive this skill
    tags: tuple[str, ...]  # kebab-case labels for filtering / grouping
    required_tools: tuple[str, ...]  # callable tools required before this skill is exposed
    required_artifacts: tuple[str, ...]  # artifact types this skill teaches
    required_skills: tuple[str, ...]  # skills the dependency graph includes with this skill
    enabled_env: str | None  # optional env var that must equal "1" for discovery
    files: dict[str, str]  # path → content
    frontmatter: dict[str, JsonValue]
    is_templated: bool  # True when body + files are Jinja templates rendered per-tenant at bootstrap


def _default_skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


SkillLayer = tuple[str, Path]


def load_skill_defaults() -> list[SkillDefault]:
    """Return the process-wide discovery of code-shipped skill defaults.

    Layers are base content roots, then the framework root, then extension
    content roots. The first skill registered for a name wins: base content can
    replace a framework generic skill, while extensions can only add new
    skills. Discovery walks the disk once per distinct set of roots and follows
    ``AGENTFLOW_STRICT_DISCOVERY``; extension resource policies are applied on
    every call.
    """
    layers: tuple[SkillLayer, ...] = (
        *(("base", base_root) for base_root in base_skill_roots()),
        ("framework", _default_skills_root()),
        *(("extension", extension_root) for extension_root in extension_skill_roots()),
    )
    return [
        replace(skill, default_agents=tuple(policy.default_agents))
        if (policy := extension_contribution_registry.resource_policy("skill", skill.name)) is not None
        else skill
        for skill in _discover_skill_layers(layers, strict=config_settings.AGENTFLOW_STRICT_DISCOVERY)
    ]


@functools.cache
def _discover_skill_layers(layers: tuple[SkillLayer, ...], *, strict: bool) -> tuple[SkillDefault, ...]:
    """Scan every layer in order; a name already registered by an earlier layer is skipped with a warning."""
    discovered: list[SkillDefault] = []
    layer_by_name: dict[str, str] = {}
    for layer, root in layers:
        for skill in scan_skill_root(root, strict=strict):
            shadowed = layer_by_name.get(skill.name)
            if shadowed is not None:
                logger.warning(
                    f"{layer.capitalize()} skill {skill.name!r} at {root} shadows an earlier {shadowed} skill; "
                    "keeping the earlier version.",
                    event="skill.discovery.shadowed",
                    data={"name": skill.name, "root": str(root), "layer": layer, "shadowed": shadowed},
                )
                continue
            discovered.append(skill)
            layer_by_name[skill.name] = layer
    return tuple(discovered)


def clear_skill_defaults_cache() -> None:
    """Forget the process-wide skill discovery. Test fixtures only."""
    _discover_skill_layers.cache_clear()


def default_skill_ids_for_new_agents() -> list[str]:
    """Return the ordered skill selection shown when creating an agent."""
    defaults_by_name = {default.name: default for default in load_skill_defaults()}
    names = default_new_agent_skill_names()
    missing = [name for name in names if name not in defaults_by_name]
    if missing:
        raise RuntimeError(f"Unknown new-agent skill defaults: {missing}")
    return [defaults_by_name[name].id for name in names]


def default_new_agent_skill_names() -> tuple[str, ...]:
    """Return core and extension-provided new-agent skill defaults in stable order."""
    extension_names = extension_contribution_registry.new_agent_skill_defaults()
    return DEFAULT_NEW_AGENT_SKILL_NAMES + tuple(
        name for name in extension_names if name not in DEFAULT_NEW_AGENT_SKILL_NAMES
    )


def scan_skill_root(base: Path, *, strict: bool) -> list[SkillDefault]:
    """Walk ``<base>/<name>/SKILL.md`` in one root and return parsed SkillDefaults.

    Directories starting with ``_`` (template copy-starting-points) or ``.``
    (dotfiles) are skipped. Invalid SKILL.md content logs an error and is
    skipped by default; strict mode raises so validation/CI can fail fast.
    """
    if not base.is_dir():
        return []

    out: list[SkillDefault] = []
    for skill_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        try:
            skill = _load_one(skill_dir, strict=strict)
            if _skill_enabled(skill):
                out.append(skill)
        except (ValueError, TypeError) as e:
            if strict:
                raise
            logger.error(
                f"Skipping invalid skill default at {skill_dir}: {e}",
                event="skill.discovery.invalid",
                data={"path": str(skill_dir), "error": str(e)},
            )
    return out


def _load_one(skill_dir: Path, *, strict: bool) -> SkillDefault:
    skill_md = _find_skill_md(skill_dir)
    if skill_md is None:
        raise ValueError(f"Missing SKILL.md in {skill_dir}")

    name, _ = split_order_prefix(skill_dir.name)
    document = parse_skill_document(skill_md.read_text(encoding="utf-8"), source_name=skill_md.name, inferred_name=name)
    ignored = ignored_skill_frontmatter_fields(document.frontmatter)
    if ignored:
        logger.warning(f"Skill {name!r} preserves frontmatter fields without applying them: {ignored}")

    files: dict[str, str] = {}
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.name == skill_md.name:
            continue
        try:
            relative_path = str(path.relative_to(skill_dir))
            if relative_path.endswith(".j2"):
                relative_path = relative_path[:-3]
            if relative_path.endswith(BASE64_GZIP_SUPPORT_FILE_SUFFIX):
                relative_path = relative_path[: -len(BASE64_GZIP_SUPPORT_FILE_SUFFIX)]
            elif relative_path.endswith(GZIP_SUPPORT_FILE_SUFFIX):
                relative_path = relative_path[: -len(GZIP_SUPPORT_FILE_SUFFIX)]
            files[relative_path] = _read_support_file(path)
        except (OSError, UnicodeDecodeError, ValueError, binascii.Error, gzip.BadGzipFile) as e:
            if strict:
                raise ValueError(f"Unreadable skill file {path}: {e}") from e
            logger.error(
                f"Skipping unreadable skill file {path}: {e}",
                event="skill.discovery.unreadable_file",
                data={"path": str(path), "error": str(e)},
            )

    return SkillDefault(
        id=skill_id_for(document.name),
        name=document.name,
        description=document.description,
        body=document.body,
        default_agents=() if document.default_agents is None else document.default_agents,
        tags=tuple(document.tags),
        required_tools=tuple(document.required_tools),
        required_artifacts=tuple(document.required_artifacts),
        required_skills=tuple(document.required_skills),
        enabled_env=document.enabled_env,
        files=files,
        is_templated=skill_md.name.endswith(".j2"),
        frontmatter=document.frontmatter,
    )


def _read_support_file(path: Path) -> str:
    if path.name.endswith(GZIP_SUPPORT_FILE_SUFFIX) and not path.name.endswith(BASE64_GZIP_SUPPORT_FILE_SUFFIX):
        return gzip.decompress(path.read_bytes()).decode("utf-8")

    content = path.read_text(encoding="utf-8")
    if not path.name.endswith(BASE64_GZIP_SUPPORT_FILE_SUFFIX):
        return content
    compressed = base64.b64decode("".join(content.split()), validate=True)
    return gzip.decompress(compressed).decode("utf-8")


def _find_skill_md(skill_dir: Path) -> Path | None:
    """Return the folder's ``SKILL.md`` or templated ``SKILL.md.j2``; declaring both is an error."""
    # Inspect directory entries by their exact names. Direct ``is_file``
    # probes accept ``skill.md`` as ``SKILL.md`` on case-insensitive filesystems.
    files = {path.name: path for path in skill_dir.iterdir() if path.is_file()}
    candidates = [files[filename] for filename in ("SKILL.md.j2", "SKILL.md") if filename in files]
    if len(candidates) > 1:
        raise ValueError(f"{skill_dir} contains both SKILL.md and SKILL.md.j2; keep exactly one")
    return candidates[0] if candidates else None


def _skill_enabled(skill: SkillDefault) -> bool:
    if skill.enabled_env is None:
        return True
    return os.getenv(skill.enabled_env) == "1"


__all__ = [
    "DEFAULT_NEW_AGENT_SKILL_NAMES",
    "SkillDefault",
    "clear_skill_defaults_cache",
    "default_skill_ids_for_new_agents",
    "default_new_agent_skill_names",
    "load_skill_defaults",
    "scan_skill_root",
    "skill_id_for",
]
