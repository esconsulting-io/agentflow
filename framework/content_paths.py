"""
Resolution helpers for external content roots.

An installation can define its baseline agent behavior by setting
``AGENTFLOW_BASE_CONTENT_PATHS`` to one or more base directories. Each base
directory has the same shape as the framework's top-level layout:

    <base>/
      prompts/static/<name>/PROMPT.md
      prompts/dynamic/<name>/PROMPT.py
      artifacts/<type>/ARTIFACT.py
      skills/<name>/SKILL.md
      knowledge_bases/<name>/KB.yaml
      mentions/MENTIONS.py

``AGENTFLOW_EXTENSION_CONTENT_PATHS`` uses the same layout for additive
content loaded after the effective base.

Bundled content packs live under ``content_packs/`` in the repo. Every pack
directory has the same layout as a content root and contributes its mention
definitions, entity resolvers, and prompt blocks unless
``AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED`` is explicitly false. A fork with no
``content_packs/`` directory loads nothing. The framework hardcodes no pack name.

This module is the single source of truth for converting the env-var settings
into ``Path`` objects for each content kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config.settings import (
    AGENTFLOW_BASE_CONTENT_PATHS,
    AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED,
    AGENTFLOW_EXTENSION_CONTENT_PATHS,
)

_SUPPORTED_CONTENT_SUBDIRS = (
    "prompts",
    "artifacts",
    "skills",
    "knowledge_bases",
    "mentions",
    "entity_resolvers",
    "context/resolvers",
)
_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION = ", ".join(_SUPPORTED_CONTENT_SUBDIRS)


@dataclass(frozen=True, slots=True)
class ContentRoots:
    """Resolved content roots plus author-facing validation warnings."""

    roots: tuple[Path, ...]
    warnings: tuple[str, ...]


def _resolve_content_roots(
    entries: list[str],
    *,
    env_var: str,
    fail_on_warning: bool = False,
) -> ContentRoots:
    """Resolve configured content roots for validation and discovery."""
    roots: list[Path] = []
    warnings: list[str] = []
    seen: set[Path] = set()
    for entry in entries:
        path = Path(entry).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        if not path.exists():
            warnings.append(f"{env_var} entry does not exist: {path}")
            continue
        if not path.is_dir():
            warnings.append(f"{env_var} entry is not a directory: {path}")
            continue
        if not any((path / subdir).is_dir() for subdir in _SUPPORTED_CONTENT_SUBDIRS):
            warnings.append(
                f"{env_var} entry contains no supported content subdirectories "
                f"({_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION}): {path}"
            )
        roots.append(path)
    if fail_on_warning and warnings:
        raise ValueError("; ".join(warnings))
    return ContentRoots(roots=tuple(roots), warnings=tuple(warnings))


def resolve_base_content_roots() -> ContentRoots:
    """Resolve configured ``AGENTFLOW_BASE_CONTENT_PATHS`` entries.

    Base content defines the installation baseline, so invalid configured
    roots are fatal instead of silently falling back to framework defaults.
    """
    return _resolve_content_roots(
        AGENTFLOW_BASE_CONTENT_PATHS,
        env_var="AGENTFLOW_BASE_CONTENT_PATHS",
        fail_on_warning=True,
    )


def resolve_extension_content_roots() -> ContentRoots:
    """Resolve configured ``AGENTFLOW_EXTENSION_CONTENT_PATHS`` entries."""
    return _resolve_content_roots(
        AGENTFLOW_EXTENSION_CONTENT_PATHS,
        env_var="AGENTFLOW_EXTENSION_CONTENT_PATHS",
    )


def _base_dirs() -> list[Path]:
    """Resolve every configured base content root to an absolute Path."""
    return list(resolve_base_content_roots().roots)


def _extension_dirs() -> list[Path]:
    """Resolve every configured extension content root to an absolute Path that exists."""
    return list(resolve_extension_content_roots().roots)


def _bundled_content_pack_dirs() -> list[Path]:
    """Return bundled content-pack roots under ``content_packs/`` when enabled.

    Each non-underscore/dot directory under ``content_packs/`` is a pack; a fork
    with no ``content_packs/`` directory loads nothing. Any pack dropped under
    ``content_packs/`` is picked up with no framework code change.
    """
    if not AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED:
        return []
    packs_dir = Path(__file__).resolve().parents[1] / "content_packs"
    if not packs_dir.is_dir():
        return []
    return sorted(p for p in packs_dir.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))


def _roots(dirs: list[Path], subdir: str) -> list[Path]:
    """Return each existing ``<dir>/<subdir>`` for the given content-source dirs."""
    return [d / subdir for d in dirs if (d / subdir).is_dir()]


def validate_content_paths() -> list[str]:
    """Return author-facing warnings for configured extension content roots."""
    return list(resolve_extension_content_roots().warnings)


def base_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured base content root."""
    return _roots(_base_dirs(), "prompts")


def bundled_content_pack_prompt_roots() -> list[Path]:
    """Return ``prompts`` roots from bundled content packs."""
    return _roots(_bundled_content_pack_dirs(), "prompts")


def extension_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured extension content root."""
    return _roots(_extension_dirs(), "prompts")


def base_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured base content root."""
    return _roots(_base_dirs(), "artifacts")


def extension_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured extension content root."""
    return _roots(_extension_dirs(), "artifacts")


def base_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured base content root."""
    return _roots(_base_dirs(), "skills")


def extension_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured extension content root."""
    return _roots(_extension_dirs(), "skills")


def base_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured base content root."""
    return _roots(_base_dirs(), "knowledge_bases")


def extension_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured extension content root."""
    return _roots(_extension_dirs(), "knowledge_bases")


def base_mention_roots() -> list[Path]:
    """Return ``<base>/mentions`` for each configured base content root."""
    return _roots(_base_dirs(), "mentions")


def bundled_content_pack_mention_roots() -> list[Path]:
    """Return ``mentions`` roots from bundled content packs."""
    return _roots(_bundled_content_pack_dirs(), "mentions")


def extension_mention_roots() -> list[Path]:
    """Return ``<base>/mentions`` for each configured extension content root."""
    return _roots(_extension_dirs(), "mentions")


def _entity_resolver_roots(base_dirs: list[Path]) -> list[Path]:
    """Return entity-resolver roots from configured content roots."""
    roots: list[Path] = []
    for base in base_dirs:
        for candidate in (base / "entity_resolvers", base / "context" / "resolvers"):
            if candidate.is_dir():
                roots.append(candidate)
    return roots


def base_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from configured base content roots."""
    return _entity_resolver_roots(_base_dirs())


def bundled_content_pack_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from bundled content packs."""
    return _entity_resolver_roots(_bundled_content_pack_dirs())


def extension_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from configured extension content roots."""
    return _entity_resolver_roots(_extension_dirs())


__all__ = [
    "ContentRoots",
    "base_artifact_roots",
    "base_entity_resolver_roots",
    "base_knowledge_base_roots",
    "base_mention_roots",
    "base_prompt_roots",
    "base_skill_roots",
    "bundled_content_pack_entity_resolver_roots",
    "bundled_content_pack_mention_roots",
    "bundled_content_pack_prompt_roots",
    "extension_artifact_roots",
    "extension_entity_resolver_roots",
    "extension_knowledge_base_roots",
    "extension_mention_roots",
    "extension_prompt_roots",
    "extension_skill_roots",
    "resolve_base_content_roots",
    "resolve_extension_content_roots",
    "validate_content_paths",
]
