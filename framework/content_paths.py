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

The bundled Syncly compatibility pack is enabled by default and contributes
Syncly-specific mention definitions and entity resolvers unless
``AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED`` is explicitly false.

This module is the single source of truth for converting the env-var settings
into ``Path`` objects for each content kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config.settings import (
    AGENTFLOW_BASE_CONTENT_PATHS,
    AGENTFLOW_EXTENSION_CONTENT_PATHS,
    AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED,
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


def _bundled_syncly_content_dirs() -> list[Path]:
    """Return bundled Syncly content roots when the compatibility pack is enabled."""
    if not AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED:
        return []
    root = Path(__file__).resolve().parents[1] / "content_packs" / "syncly"
    return [root] if root.is_dir() else []


def validate_content_paths() -> list[str]:
    """Return author-facing warnings for configured extension content roots."""
    return list(resolve_extension_content_roots().warnings)


def base_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured base content root."""
    return [base / "prompts" for base in _base_dirs() if (base / "prompts").is_dir()]


def extension_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured extension content root."""
    return [base / "prompts" for base in _extension_dirs() if (base / "prompts").is_dir()]


def base_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured base content root."""
    return [base / "artifacts" for base in _base_dirs() if (base / "artifacts").is_dir()]


def extension_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured extension content root."""
    return [base / "artifacts" for base in _extension_dirs() if (base / "artifacts").is_dir()]


def base_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured base content root."""
    return [base / "skills" for base in _base_dirs() if (base / "skills").is_dir()]


def extension_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured extension content root."""
    return [base / "skills" for base in _extension_dirs() if (base / "skills").is_dir()]


def base_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured base content root."""
    return [base / "knowledge_bases" for base in _base_dirs() if (base / "knowledge_bases").is_dir()]


def extension_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured extension content root."""
    return [base / "knowledge_bases" for base in _extension_dirs() if (base / "knowledge_bases").is_dir()]


def base_mention_roots() -> list[Path]:
    """Return ``<base>/mentions`` for each configured base content root."""
    return [base / "mentions" for base in _base_dirs() if (base / "mentions").is_dir()]


def bundled_syncly_mention_roots() -> list[Path]:
    """Return ``mentions`` roots from the bundled Syncly compatibility content pack."""
    return [base / "mentions" for base in _bundled_syncly_content_dirs() if (base / "mentions").is_dir()]


def extension_mention_roots() -> list[Path]:
    """Return ``<base>/mentions`` for each configured extension content root."""
    return [base / "mentions" for base in _extension_dirs() if (base / "mentions").is_dir()]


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


def bundled_syncly_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from the bundled Syncly compatibility content pack."""
    return _entity_resolver_roots(_bundled_syncly_content_dirs())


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
    "bundled_syncly_entity_resolver_roots",
    "bundled_syncly_mention_roots",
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
