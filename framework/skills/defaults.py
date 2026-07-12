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
from dataclasses import dataclass, field
import gzip
import os
from pathlib import Path
import re
import unicodedata
import uuid

from framework.content_frontmatter import parse_frontmatter
from framework.content_layout import split_order_prefix
from framework.content_paths import base_skill_roots, extension_skill_roots
from framework.logging.enhanced_logger import get_logger
from framework.skills.validation import (
    MAX_DESCRIPTION_LENGTH,
    MAX_SKILL_NAME_LENGTH,
    validate_skill_required_any_tools,
    validate_skill_required_tools,
    validate_skill_tags,
)

logger = get_logger()

ALLOWED_FRONTMATTER_FIELDS = {
    "description",
    "agents",
    "tags",
    "enabled_env",
    "requires_tools",
    "requires_any_tools",
}
GZIP_SUPPORT_FILE_SUFFIX = ".gz"
BASE64_GZIP_SUPPORT_FILE_SUFFIX = ".gz.b64"
_ENV_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Stable namespace so the same skill name always maps to the same UUID
# across processes and tenants.
_SKILL_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000001")


def skill_id_for(name: str) -> str:
    """Deterministic UUID for a framework-shipped skill, keyed on name."""
    return str(uuid.uuid5(_SKILL_ID_NAMESPACE, name))


@dataclass(slots=True)
class SkillDefault:
    id: str
    name: str
    description: str
    body: str
    default_agents: list[str]  # agent class names that should auto-receive this skill
    tags: list[str] = field(default_factory=list)  # kebab-case labels for filtering / grouping
    required_tools: list[str] = field(default_factory=list)  # callable tools required before this skill is exposed
    required_any_tools: list[str] = field(default_factory=list)  # at least one must be callable
    enabled_env: str | None = None  # optional env var that must equal "1" for discovery
    files: dict[str, str] = field(default_factory=dict)  # path → content
    is_templated: bool = False  # True when body + files are Jinja templates rendered per-tenant at bootstrap


def _default_skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


def load_skill_defaults(root: Path | None = None, *, strict: bool = False) -> list[SkillDefault]:
    """Parse SKILL.md entries into SkillDefaults.

    When ``root`` is provided, scan only that directory — used by tests and
    callers who want a deterministic single-root walk.

    When ``root`` is ``None`` (the common path, e.g. tenant bootstrap), scan
    base content roots, then the framework root, then extension content roots.
    The first skill registered for a name wins: base content can replace a
    framework generic skill, while extensions can only add new skills.
    """
    if root is not None:
        return _scan_skill_root(root, strict=strict)

    out: list[SkillDefault] = []
    seen: set[str] = set()
    base_names: set[str] = set()
    framework_names: set[str] = set()

    for base_root in base_skill_roots():
        for skill in _scan_skill_root(base_root, strict=strict):
            if skill.name in seen:
                logger.warning(
                    f"Base skill {skill.name!r} at {base_root} shadows an earlier base skill; "
                    "keeping the earlier version. Rename the skill to include both.",
                    event="skill.discovery.shadowed",
                    data={
                        "name": skill.name,
                        "root": str(base_root),
                        "layer": "base",
                        "shadowed": "base",
                    },
                )
                continue
            out.append(skill)
            seen.add(skill.name)
            base_names.add(skill.name)

    for skill in _scan_skill_root(_default_skills_root(), strict=strict):
        if skill.name in seen:
            logger.warning(
                f"Framework skill {skill.name!r} is replaced by base content; keeping the base version.",
                event="skill.discovery.shadowed",
                data={"name": skill.name, "layer": "framework", "shadowed": "base"},
            )
            continue
        out.append(skill)
        seen.add(skill.name)
        framework_names.add(skill.name)

    for extension_root in extension_skill_roots():
        for skill in _scan_skill_root(extension_root, strict=strict):
            if skill.name in seen:
                if skill.name in base_names:
                    source = "base skill"
                    shadowed = "base"
                elif skill.name in framework_names:
                    source = "framework skill"
                    shadowed = "framework"
                else:
                    source = "earlier extension skill"
                    shadowed = "extension"
                logger.warning(
                    f"Extension skill {skill.name!r} at {extension_root} shadows a {source}; "
                    "keeping the earlier version. Rename the extension skill to include it.",
                    event="skill.discovery.shadowed",
                    data={
                        "name": skill.name,
                        "root": str(extension_root),
                        "layer": "extension",
                        "shadowed": shadowed,
                    },
                )
                continue
            out.append(skill)
            seen.add(skill.name)
    return out


def _scan_skill_root(base: Path, *, strict: bool = False) -> list[SkillDefault]:
    """Walk ``<base>/<name>/SKILL.md`` and return parsed SkillDefaults.

    Directories starting with ``_`` (template copy-starting-points) or ``.``
    (dotfiles) are skipped. Invalid SKILL.md content logs a warning and is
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
            logger.error(f"Skipping invalid skill default at {skill_dir}: {e}")
    return out


def _load_one(skill_dir: Path, *, strict: bool = False) -> SkillDefault:
    skill_md = _find_skill_md(skill_dir)
    if skill_md is None:
        raise ValueError(f"Missing SKILL.md in {skill_dir}")

    is_templated = skill_md.name.endswith(".j2")

    name, _ = split_order_prefix(unicodedata.normalize("NFKC", skill_dir.name))
    metadata, raw_body = parse_frontmatter(skill_md)
    errors = _validate(metadata, name)
    if errors:
        raise ValueError("; ".join(errors))

    description = str(metadata["description"])
    default_agents = _validate_default_agents(metadata.get("agents"))
    tags = validate_skill_tags(metadata.get("tags"))
    required_tools = validate_skill_required_tools(metadata.get("requires_tools"))
    required_any_tools = validate_skill_required_any_tools(metadata.get("requires_any_tools"))
    enabled_env = _validated_enabled_env(metadata.get("enabled_env"))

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
            logger.warning(f"Skipping unreadable skill file {path}: {e}")

    return SkillDefault(
        id=skill_id_for(name),
        name=name,
        description=description,
        body=raw_body.strip(),
        default_agents=default_agents,
        tags=tags,
        required_tools=required_tools,
        required_any_tools=required_any_tools,
        enabled_env=enabled_env,
        files=files,
        is_templated=is_templated,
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
    for filename in ("SKILL.md.j2", "skill.md.j2", "SKILL.md", "skill.md"):
        candidate = skill_dir / filename
        if candidate.is_file():
            return candidate
    return None


def _validate(metadata: dict, folder_name: str) -> list[str]:
    """Validate frontmatter and the folder-derived canonical name.

    ``folder_name`` is already NFKC-normalized and prefix-stripped. Rejecting
    ``name:`` in frontmatter keeps the folder as the single source of truth
    for the canonical identifier.
    """
    errors: list[str] = []

    extras = set(metadata) - ALLOWED_FRONTMATTER_FIELDS
    if extras:
        errors.append(
            f"Unexpected frontmatter fields: {sorted(extras)}. Allowed: {sorted(ALLOWED_FRONTMATTER_FIELDS)}."
        )

    if len(folder_name) > MAX_SKILL_NAME_LENGTH:
        errors.append(f"Skill folder '{folder_name}' exceeds {MAX_SKILL_NAME_LENGTH} chars")
    if folder_name != folder_name.lower():
        errors.append(f"Skill folder '{folder_name}' must be lowercase")
    if folder_name.startswith("-") or folder_name.endswith("-") or "--" in folder_name:
        errors.append(f"Invalid hyphen placement in skill folder '{folder_name}'")
    if not all(c.isalnum() or c == "-" for c in folder_name):
        errors.append(f"Skill folder '{folder_name}' contains invalid characters")

    description = metadata.get("description")
    if not isinstance(description, str) or not description:
        errors.append("Field 'description' must be a non-empty string")
    elif description != description.strip():
        errors.append("Field 'description' cannot contain surrounding whitespace")
    elif len(description) > MAX_DESCRIPTION_LENGTH:
        errors.append(f"Description exceeds {MAX_DESCRIPTION_LENGTH} chars ({len(description)})")

    agents = metadata.get("agents")
    try:
        _validate_default_agents(agents)
    except ValueError as exc:
        errors.append(str(exc))

    tags = metadata.get("tags")
    try:
        validate_skill_tags(tags)
    except ValueError as exc:
        errors.append(str(exc))

    requires_tools = metadata.get("requires_tools")
    try:
        validate_skill_required_tools(requires_tools)
    except ValueError as exc:
        errors.append(str(exc))

    requires_any_tools = metadata.get("requires_any_tools")
    try:
        validate_skill_required_any_tools(requires_any_tools)
    except ValueError as exc:
        errors.append(str(exc))

    if isinstance(requires_tools, list) and isinstance(requires_any_tools, list):
        overlap = {item for item in requires_tools if isinstance(item, str)} & {
            item for item in requires_any_tools if isinstance(item, str)
        }
        if overlap:
            errors.append(
                "The same tool cannot appear in both requires_tools and requires_any_tools: "
                f"{', '.join(sorted(overlap))}"
            )

    enabled_env = metadata.get("enabled_env")
    if enabled_env is not None:
        if not isinstance(enabled_env, str) or not enabled_env:
            errors.append("Field 'enabled_env' must be a non-empty string")
        elif enabled_env != enabled_env.strip():
            errors.append("Field 'enabled_env' cannot contain surrounding whitespace")
        elif not _ENV_NAME_PATTERN.match(enabled_env):
            errors.append(
                f"Field 'enabled_env' must be an uppercase environment variable name "
                f"(matches {_ENV_NAME_PATTERN.pattern})"
            )

    return errors


def _validate_default_agents(raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Field 'agents' must be a list of strings")
    validated: list[str] = []
    seen: set[str] = set()
    for index, agent in enumerate(raw):
        if not isinstance(agent, str) or not agent:
            raise ValueError("Field 'agents' must contain only non-empty strings")
        if agent != agent.strip():
            raise ValueError(f"Agent at index {index} cannot contain leading or trailing whitespace")
        if agent in seen:
            raise ValueError(f"Duplicate agent '{agent}'")
        validated.append(agent)
        seen.add(agent)
    return validated


def _validated_enabled_env(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def _skill_enabled(skill: SkillDefault) -> bool:
    if skill.enabled_env is None:
        return True
    return os.getenv(skill.enabled_env) == "1"


__all__ = ["SkillDefault", "load_skill_defaults", "skill_id_for"]
