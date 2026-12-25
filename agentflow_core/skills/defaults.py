"""
Code-shipped skill defaults — read at bootstrap time and upserted into each
tenant's ``skills`` + ``skill_files`` tables.

Authoring lives in ``skills/<name>/SKILL.md`` (frontmatter + body) under base
content roots, the repo root, or extension content roots, with optional support
files alongside. The folder name is the canonical skill identifier —
frontmatter carries description, optional agent targeting, and optional tags.
An invalid ``SKILL.md`` or an unreadable support file fails discovery. Numeric prefixes (``10-foo``) are stripped
from the name the same way prompts handle ordering.

A skill folder may instead use ``SKILL.md.j2`` (and ``.md.j2`` support files)
to declare a Jinja-templated skill whose body is rendered per-tenant at
bootstrap with structured data (e.g. the brand skill's ``brand_profile``).
The loader treats templated skills as raw strings, strips ``.j2`` from file
paths so consumers see canonical filenames, and flags the SkillDefault with
``is_templated=True``. Rendering happens in the bootstrap layer, not here.
A ``.gz`` support file is stored decompressed under its path without ``.gz``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import functools
import gzip
from pathlib import Path
import uuid
import zlib

from pydantic import JsonValue

from agentflow_core.content_layout import is_bytecode_only_directory, split_order_prefix
from agentflow_core.content_paths import content_sources
from agentflow_core.content_sources import ContentLayer, ContentSource, validate_extension_collision
from agentflow_core.content_sources.registry import content_report
from agentflow_core.core_paths import BUNDLED_ROOT
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.skills.document import ignored_skill_frontmatter_fields, parse_skill_document

logger = get_logger()

_GZIP_SUFFIX = ".gz"
_TEMPLATE_SUFFIX = ".j2"

# Stable namespace so the same skill name always maps to the same UUID
# across processes and tenants.
_SKILL_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000001")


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
    files: dict[str, str]  # path → content
    frontmatter: dict[str, JsonValue]
    is_templated: bool  # True when body + files are Jinja templates rendered per-tenant at bootstrap


def default_skills_root() -> Path:
    return BUNDLED_ROOT / "skills"


SkillLayer = tuple[ContentLayer, Path]


def load_skill_defaults() -> list[SkillDefault]:
    """Return the process-wide discovery of code-shipped skill defaults.

    Layers are base content roots, then the framework root, then extension
    content roots. The first skill registered for a name wins: base content can
    replace a framework generic skill, while extensions can only add new
    skills. Discovery walks the disk once per distinct set of roots and raises on
    the first invalid skill; extension resource policies are applied on every
    call.
    """
    layers: tuple[SkillLayer, ...] = tuple(
        (source.layer, source.root)
        for source in content_sources("skills", framework_root=default_skills_root())
        if source.root is not None
    )
    return [
        replace(skill, default_agents=tuple(policy.default_agents))
        if (policy := contributed_resources.resource_policy("skill", skill.name)) is not None
        else skill
        for skill in _discover_skill_layers(layers)
    ]


@functools.cache
def _discover_skill_layers(layers: tuple[SkillLayer, ...]) -> tuple[SkillDefault, ...]:
    """Scan every layer in order; a name already registered by an earlier layer is skipped with a warning."""
    discovered: list[SkillDefault] = []
    source_by_name: dict[str, ContentSource] = {}
    for layer, root in layers:
        report = content_report(root) if layer == "extension" else None
        for skill in scan_skill_root(root):
            previous = source_by_name.get(skill.name)
            shadowed = previous.layer if previous is not None else None
            if shadowed is not None:
                validate_extension_collision("skill", skill.name, previous, ContentSource(layer, root))
                if report is not None:
                    report.replaced.add(
                        f"skill {skill.name!r} by the earlier {shadowed} skill. Rename yours to keep both."
                    )
                    continue
                logger.warning(
                    f"{layer.capitalize()} skill {skill.name!r} at {root} shadows an earlier {shadowed} skill; "
                    "keeping the earlier version.",
                    event="skill.discovery.shadowed",
                    data={"name": skill.name, "root": str(root), "layer": layer, "shadowed": shadowed},
                )
                continue
            if report is not None:
                report.add("skill", skill.name)
            discovered.append(skill)
            source_by_name[skill.name] = ContentSource(layer, root)
    return tuple(discovered)


def clear_skill_defaults_cache() -> None:
    """Forget the process-wide skill discovery. Test fixtures only."""
    _discover_skill_layers.cache_clear()


def scan_skill_root(base: Path) -> list[SkillDefault]:
    """Walk ``<base>/<name>/SKILL.md`` in one root and return parsed SkillDefaults.

    Directories starting with ``_`` (template copy-starting-points) or ``.``
    (dotfiles) are skipped. An invalid skill raises ``ValueError``.
    """
    if not base.is_dir():
        return []
    discovered = []
    directories: dict[str, Path] = {}
    for skill_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        if is_bytecode_only_directory(skill_dir):
            continue
        skill = _load_one(skill_dir)
        if skill.name in directories:
            raise ValueError(f"Duplicate skill name {skill.name!r} in {directories[skill.name]} and {skill_dir}")
        discovered.append(skill)
        directories[skill.name] = skill_dir
    return discovered


def _load_one(skill_dir: Path) -> SkillDefault:
    skill_md = _find_skill_md(skill_dir)
    if skill_md is None:
        raise ValueError(f"Missing SKILL.md in {skill_dir}")

    name, _ = split_order_prefix(skill_dir.name)
    document = parse_skill_document(skill_md.read_text(encoding="utf-8"), source_name=skill_md.name, inferred_name=name)
    ignored = ignored_skill_frontmatter_fields(document.frontmatter)
    if ignored:
        logger.warning(
            f"Skill {name!r} preserves frontmatter fields without applying them: {ignored}",
            event="skill.discovery.ignored_frontmatter",
            data={"name": name, "fields": ignored},
        )

    files = dict(
        _read_support_file(skill_dir, path)
        for path in sorted(skill_dir.rglob("*"))
        if path.is_file() and path.name != skill_md.name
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
        files=files,
        is_templated=skill_md.name.endswith(_TEMPLATE_SUFFIX),
        frontmatter=document.frontmatter,
    )


def _read_support_file(skill_dir: Path, path: Path) -> tuple[str, str]:
    """Return a support file's stored path and text content.

    A ``.gz`` file is decompressed and stored without ``.gz``; a ``.j2`` file
    is stored raw without ``.j2``.
    """
    relative_path = str(path.relative_to(skill_dir))
    try:
        if relative_path.endswith(_GZIP_SUFFIX):
            return relative_path.removesuffix(_GZIP_SUFFIX), gzip.decompress(path.read_bytes()).decode("utf-8")
        return relative_path.removesuffix(_TEMPLATE_SUFFIX), path.read_text(encoding="utf-8")
    except (OSError, EOFError, UnicodeDecodeError, zlib.error) as e:
        raise ValueError(f"Unreadable skill file {path}: {e}") from e


def _find_skill_md(skill_dir: Path) -> Path | None:
    """Return the folder's ``SKILL.md`` or templated ``SKILL.md.j2``; declaring both is an error."""
    # Inspect directory entries by their exact names. Direct ``is_file``
    # probes accept ``skill.md`` as ``SKILL.md`` on case-insensitive filesystems.
    files = {path.name: path for path in skill_dir.iterdir() if path.is_file()}
    candidates = [files[filename] for filename in ("SKILL.md.j2", "SKILL.md") if filename in files]
    if len(candidates) > 1:
        raise ValueError(f"{skill_dir} contains both SKILL.md and SKILL.md.j2; keep exactly one")
    return candidates[0] if candidates else None
