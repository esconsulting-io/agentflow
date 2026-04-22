"""
Framework-shipped skill defaults — read at bootstrap time and upserted into
each tenant's ``skills`` + ``skill_files`` tables.

Authoring lives in ``skills/<name>/SKILL.md`` (frontmatter + body) at the repo
root, with optional support files alongside. The agent runtime never reads
these files; bootstrap converts them to DB rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import unicodedata
import uuid

from framework.content_frontmatter import parse_frontmatter
from framework.content_paths import customer_skill_roots
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
ALLOWED_FRONTMATTER_FIELDS = {"name", "description", "agents"}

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
    files: dict[str, str] = field(default_factory=dict)  # path → content


def _default_skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


def load_skill_defaults(root: Path | None = None) -> list[SkillDefault]:
    """Parse SKILL.md entries into SkillDefaults.

    When ``root`` is provided, scan only that directory — used by tests and
    callers who want a deterministic single-root walk.

    When ``root`` is ``None`` (the common path, e.g. tenant bootstrap), scan
    the framework root *and* every directory returned by
    ``customer_skill_roots()``. Framework defaults load first; a customer
    skill whose name matches a framework skill is logged and skipped —
    the framework version wins. This mirrors ``register_default``'s
    setdefault-based first-wins semantics for artifacts.
    """
    if root is not None:
        return _scan_skill_root(root)

    out = _scan_skill_root(_default_skills_root())
    framework_names = {s.name for s in out}
    seen = set(framework_names)
    for customer_root in customer_skill_roots():
        for skill in _scan_skill_root(customer_root):
            if skill.name in seen:
                # Distinguish framework-shadow (most common) from
                # customer-shadow (two customer roots with the same
                # skill name). The second is unusual but not impossible —
                # the previous log incorrectly blamed "framework" in
                # both cases.
                source = "framework skill" if skill.name in framework_names else "earlier customer skill"
                logger.warning(
                    f"Customer skill {skill.name!r} at {customer_root} shadows a {source}; "
                    "keeping the earlier version. Rename the customer skill to include it.",
                    event="skill.discovery.shadowed",
                    data={
                        "name": skill.name,
                        "customer_root": str(customer_root),
                        "shadowed": "framework" if skill.name in framework_names else "customer",
                    },
                )
                continue
            out.append(skill)
            seen.add(skill.name)
    return out


def _scan_skill_root(base: Path) -> list[SkillDefault]:
    """Walk ``<base>/<name>/SKILL.md`` and return parsed SkillDefaults.

    Directories starting with ``_`` (template copy-starting-points) or ``.``
    (dotfiles) are skipped. Invalid SKILL.md content logs a warning and is
    skipped — a single broken skill can't take down tenant bootstrap.
    """
    if not base.is_dir():
        return []

    out: list[SkillDefault] = []
    for skill_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        try:
            out.append(_load_one(skill_dir))
        except (ValueError, TypeError) as e:
            logger.warning(f"Skipping invalid skill default at {skill_dir}: {e}")
    return out


def _load_one(skill_dir: Path) -> SkillDefault:
    skill_md = _find_skill_md(skill_dir)
    if skill_md is None:
        raise ValueError(f"Missing SKILL.md in {skill_dir}")

    metadata, raw_body = parse_frontmatter(skill_md)
    errors = _validate(metadata, skill_dir)
    if errors:
        raise ValueError("; ".join(errors))

    name = unicodedata.normalize("NFKC", str(metadata["name"]).strip())
    description = str(metadata["description"]).strip()
    raw_agents = metadata.get("agents") or []
    default_agents = list(dict.fromkeys(str(a).strip() for a in raw_agents if str(a).strip()))

    files: dict[str, str] = {}
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.name == skill_md.name:
            continue
        try:
            files[str(path.relative_to(skill_dir))] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"Skipping unreadable skill file {path}: {e}")

    return SkillDefault(
        id=skill_id_for(name),
        name=name,
        description=description,
        body=raw_body.strip(),
        default_agents=default_agents,
        files=files,
    )


def _find_skill_md(skill_dir: Path) -> Path | None:
    for filename in ("SKILL.md", "skill.md"):
        candidate = skill_dir / filename
        if candidate.is_file():
            return candidate
    return None


def _validate(metadata: dict, skill_dir: Path) -> list[str]:
    errors: list[str] = []

    extras = set(metadata) - ALLOWED_FRONTMATTER_FIELDS
    if extras:
        errors.append(
            f"Unexpected frontmatter fields: {sorted(extras)}. Allowed: {sorted(ALLOWED_FRONTMATTER_FIELDS)}."
        )

    name = metadata.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("Field 'name' must be a non-empty string")
    else:
        normalized = unicodedata.normalize("NFKC", name.strip())
        if len(normalized) > MAX_SKILL_NAME_LENGTH:
            errors.append(f"Skill name '{normalized}' exceeds {MAX_SKILL_NAME_LENGTH} chars")
        if normalized != normalized.lower():
            errors.append(f"Skill name '{normalized}' must be lowercase")
        if normalized.startswith("-") or normalized.endswith("-") or "--" in normalized:
            errors.append(f"Invalid hyphen placement in skill name '{normalized}'")
        if not all(c.isalnum() or c == "-" for c in normalized):
            errors.append(f"Skill name '{normalized}' contains invalid characters")
        if unicodedata.normalize("NFKC", skill_dir.name) != normalized:
            errors.append(f"Directory '{skill_dir.name}' must match skill name '{normalized}'")

    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append("Field 'description' must be a non-empty string")
    elif len(description) > MAX_DESCRIPTION_LENGTH:
        errors.append(f"Description exceeds {MAX_DESCRIPTION_LENGTH} chars ({len(description)})")

    agents = metadata.get("agents")
    if agents is not None:
        if not isinstance(agents, list):
            errors.append("Field 'agents' must be a list of agent names")
        elif not all(isinstance(a, str) and a.strip() for a in agents):
            errors.append("Field 'agents' must contain only non-empty strings")

    return errors


__all__ = ["SkillDefault", "load_skill_defaults", "skill_id_for"]
