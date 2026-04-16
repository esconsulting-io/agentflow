"""
Skill registry for filesystem-based SKILL.md bundles.

Progressive disclosure for LLM context:
- Level 1 (system prompt): skill name + description, injected at startup
- Level 2 (on activation): full SKILL.md body, returned via load_skill tool
- Level 3 (on demand): support files, returned via load_skill with file_path
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import unicodedata

import yaml

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_COMPATIBILITY_LENGTH = 500

ALLOWED_FRONTMATTER_FIELDS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
    "agents",
}


@dataclass(slots=True)
class Skill:
    """Discovered skill metadata and cached SKILL.md body."""

    name: str
    description: str
    root: Path
    body: str
    agents: list[str]


class SkillRegistry:
    """In-memory registry for discovered skills."""

    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}

    def clear(self) -> None:
        """Clear all discovered skills (useful for tests/reload)."""
        self._skills.clear()

    def discover(self, skill_dirs: list[Path]) -> None:
        """Discover and validate skills from the provided root directories."""
        discovered: dict[str, Skill] = {}

        for base_dir in skill_dirs:
            root = Path(base_dir).expanduser()

            if not root.exists():
                logger.debug(f"Skill directory does not exist, skipping: {root}")
                continue
            if not root.is_dir():
                logger.warning(f"Skill path is not a directory, skipping: {root}")
                continue

            skill_dirs_in_root = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
            for skill_dir in skill_dirs_in_root:
                try:
                    skill = self._load_skill(skill_dir)
                except (ValueError, TypeError, RuntimeError) as e:
                    logger.warning(f"Skipping invalid skill at '{skill_dir}': {e}")
                    continue

                if skill.name in discovered:
                    existing_root = discovered[skill.name].root
                    logger.warning(
                        f"Duplicate skill name '{skill.name}' found at '{skill_dir}'. "
                        f"Keeping existing registration from '{existing_root}'."
                    )
                    continue

                discovered[skill.name] = skill

        self._skills = discovered
        logger.info(f"Discovered {len(self._skills)} skill(s)")

    def get_catalog(self, agent_name: str | None = None) -> list[Skill]:
        """Return discovered skills, sorted by name. Filters by agent when provided."""
        normalized_agent_name = agent_name.strip() if isinstance(agent_name, str) else None
        skills = self._skills.values()
        if normalized_agent_name:
            skills = [s for s in skills if not s.agents or normalized_agent_name in s.agents]
        return sorted(skills, key=lambda skill: skill.name)

    def get_skill(self, name: str) -> Skill | None:
        """Get a skill by its unique name."""
        return self._skills.get(name)

    def load_content(self, name: str, file_path: str | None = None) -> str:
        """
        Load skill content from disk.

        - If file_path is None, returns cached SKILL.md body.
        - If file_path is provided, it must be relative to the skill root.
        """
        skill = self.get_skill(name)
        if skill is None:
            available = ", ".join(sorted(self._skills.keys())) or "none"
            raise ValueError(f"Skill '{name}' not found. Available skills: {available}")

        if not file_path:
            files = [
                str(p.relative_to(skill.root))
                for p in sorted(skill.root.rglob("*"))
                if p.is_file() and p.name != "SKILL.md"
            ]
            if files:
                listing = "\n".join(f"  {f}" for f in files)
                return f"{skill.body}\n\n---\nAvailable files (use load_skill with file_path to read):\n{listing}"
            return skill.body

        relative_path = Path(file_path)
        if relative_path.is_absolute():
            raise ValueError("file_path must be relative to the skill root")

        target_path = (skill.root / relative_path).resolve()
        skill_root = skill.root

        if target_path != skill_root and skill_root not in target_path.parents:
            raise ValueError(f"file_path '{file_path}' escapes skill root for '{name}'")
        if not target_path.is_file():
            raise ValueError(f"File '{file_path}' not found for skill '{name}'")

        return target_path.read_text(encoding="utf-8")

    def list_files(self, name: str, directory: str | None = None) -> str:
        """List files in a skill directory. Returns a newline-separated file list."""
        skill = self.get_skill(name)
        if skill is None:
            raise ValueError(f"Skill '{name}' not found.")

        base = skill.root
        if directory:
            base = (skill.root / directory).resolve()
            if skill.root not in base.parents and base != skill.root:
                raise ValueError(f"Directory '{directory}' escapes skill root")
            if not base.is_dir():
                raise ValueError(f"Directory '{directory}' not found for skill '{name}'")

        lines = []
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.name != "SKILL.md":
                lines.append(str(p.relative_to(skill.root)))
        return "\n".join(lines) if lines else "(no files)"

    def search_files(self, name: str, query: str) -> str:
        """Search file contents within a skill directory. Returns matching file paths + context lines."""
        skill = self.get_skill(name)
        if skill is None:
            raise ValueError(f"Skill '{name}' not found.")

        query_lower = query.lower()
        results = []
        for p in sorted(skill.root.rglob("*")):
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if query_lower in line.lower():
                    rel = str(p.relative_to(skill.root))
                    results.append(f"{rel}:{i}: {line.strip()}")
        return "\n".join(results[:20]) if results else f"No matches for '{query}'"

    def _load_skill(self, skill_dir: Path) -> Skill:
        skill_md_path = self._find_skill_md(skill_dir)
        if skill_md_path is None:
            raise ValueError("Missing required file: SKILL.md")

        metadata, body = self._parse_skill_document(skill_md_path)
        errors = self._validate_metadata(metadata, skill_dir)
        if errors:
            raise ValueError("; ".join(errors))

        name = unicodedata.normalize("NFKC", str(metadata["name"]).strip())
        description = str(metadata["description"]).strip()
        raw_agents = metadata.get("agents") or []
        agents = list(dict.fromkeys(str(a).strip() for a in raw_agents if str(a).strip()))
        return Skill(
            name=name,
            description=description,
            root=skill_dir.resolve(),
            body=body.strip(),
            agents=agents,
        )

    def _find_skill_md(self, skill_dir: Path) -> Path | None:
        for filename in ("SKILL.md", "skill.md"):
            candidate = skill_dir / filename
            if candidate.exists() and candidate.is_file():
                return candidate
        return None

    def _parse_skill_document(self, skill_md_path: Path) -> tuple[dict[str, Any], str]:
        content = skill_md_path.read_text(encoding="utf-8")
        if content.startswith("\ufeff"):
            content = content.lstrip("\ufeff")

        if not content.startswith("---"):
            raise ValueError("SKILL.md must start with YAML frontmatter (---)")

        parts = content.split("---", 2)
        if len(parts) < 3:
            raise ValueError("SKILL.md frontmatter not properly closed with ---")

        frontmatter = parts[1]
        body = parts[2].strip()

        try:
            metadata = yaml.safe_load(frontmatter) or {}
        except yaml.YAMLError as e:
            raise ValueError(f"Invalid YAML in SKILL.md frontmatter: {e}") from e

        if not isinstance(metadata, dict):
            raise ValueError("SKILL.md frontmatter must be a YAML mapping")

        return metadata, body

    def _validate_metadata(self, metadata: dict[str, Any], skill_dir: Path) -> list[str]:
        errors: list[str] = []

        extra_fields = set(metadata.keys()) - ALLOWED_FRONTMATTER_FIELDS
        if extra_fields:
            errors.append(
                "Unexpected fields in frontmatter: "
                f"{', '.join(sorted(extra_fields))}. "
                f"Only {sorted(ALLOWED_FRONTMATTER_FIELDS)} are allowed."
            )

        name = metadata.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append("Field 'name' must be a non-empty string")
        else:
            normalized_name = unicodedata.normalize("NFKC", name.strip())

            if len(normalized_name) > MAX_SKILL_NAME_LENGTH:
                errors.append(f"Skill name '{normalized_name}' exceeds {MAX_SKILL_NAME_LENGTH} characters")
            if normalized_name != normalized_name.lower():
                errors.append(f"Skill name '{normalized_name}' must be lowercase")
            if normalized_name.startswith("-") or normalized_name.endswith("-"):
                errors.append("Skill name cannot start or end with a hyphen")
            if "--" in normalized_name:
                errors.append("Skill name cannot contain consecutive hyphens")
            if not all(char.isalnum() or char == "-" for char in normalized_name):
                errors.append(
                    f"Skill name '{normalized_name}' contains invalid characters. "
                    "Only letters, digits, and hyphens are allowed."
                )

            normalized_dir_name = unicodedata.normalize("NFKC", skill_dir.name)
            if normalized_name != normalized_dir_name:
                errors.append(f"Directory name '{skill_dir.name}' must match skill name '{normalized_name}'")

        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip():
            errors.append("Field 'description' must be a non-empty string")
        elif len(description) > MAX_DESCRIPTION_LENGTH:
            errors.append(f"Description exceeds {MAX_DESCRIPTION_LENGTH} characters ({len(description)} chars)")

        compatibility = metadata.get("compatibility")
        if compatibility is not None:
            if not isinstance(compatibility, str):
                errors.append("Field 'compatibility' must be a string")
            elif len(compatibility) > MAX_COMPATIBILITY_LENGTH:
                errors.append(
                    f"Compatibility exceeds {MAX_COMPATIBILITY_LENGTH} characters ({len(compatibility)} chars)"
                )

        metadata_field = metadata.get("metadata")
        if metadata_field is not None and not isinstance(metadata_field, dict):
            errors.append("Field 'metadata' must be a mapping when provided")

        agents_field = metadata.get("agents")
        if agents_field is not None:
            if not isinstance(agents_field, list):
                errors.append("Field 'agents' must be a list of agent names")
            elif not all(isinstance(a, str) and a.strip() for a in agents_field):
                errors.append("Field 'agents' must contain only non-empty strings")

        return errors


global_skill_registry = SkillRegistry()
