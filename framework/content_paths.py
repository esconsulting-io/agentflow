"""
Resolution helpers for customer content roots.

A customer extends AgentFlow by setting ``ADDITIONAL_CONTENT_PATHS`` to one
or more base directories. Each base directory has the same shape as the
framework's top-level layout:

    <base>/
      prompts/static/<name>/PROMPT.md
      prompts/dynamic/<name>/PROMPT.py
      artifacts/<type>/ARTIFACT.py
      skills/<name>/SKILL.md
      knowledge_bases/<name>/KB.yaml

This module is the single source of truth for converting the env-var
setting into a list of ``Path`` objects for each content kind.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config.settings import ADDITIONAL_CONTENT_PATHS

_SUPPORTED_CONTENT_SUBDIRS = (
    "prompts",
    "artifacts",
    "skills",
    "knowledge_bases",
    "entity_resolvers",
    "context/resolvers",
)
_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION = ", ".join(_SUPPORTED_CONTENT_SUBDIRS)


@dataclass(frozen=True, slots=True)
class CustomerContentRoots:
    """Resolved customer content roots plus author-facing validation warnings."""

    roots: tuple[Path, ...]
    warnings: tuple[str, ...]


def resolve_customer_content_roots() -> CustomerContentRoots:
    """Resolve configured ``ADDITIONAL_CONTENT_PATHS`` entries for validation."""
    roots: list[Path] = []
    warnings: list[str] = []
    seen: set[Path] = set()
    for entry in ADDITIONAL_CONTENT_PATHS:
        path = Path(entry).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        if not path.exists():
            warnings.append(f"ADDITIONAL_CONTENT_PATHS entry does not exist: {path}")
            continue
        if not path.is_dir():
            warnings.append(f"ADDITIONAL_CONTENT_PATHS entry is not a directory: {path}")
            continue
        if not any((path / subdir).is_dir() for subdir in _SUPPORTED_CONTENT_SUBDIRS):
            warnings.append(
                "ADDITIONAL_CONTENT_PATHS entry contains no supported content subdirectories "
                f"({_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION}): {path}"
            )
        roots.append(path)
    return CustomerContentRoots(roots=tuple(roots), warnings=tuple(warnings))


def _base_dirs() -> list[Path]:
    """Resolve every configured content root to an absolute Path that exists."""
    return list(resolve_customer_content_roots().roots)


def validate_customer_content_paths() -> list[str]:
    """Return author-facing warnings for configured customer content roots."""
    return list(resolve_customer_content_roots().warnings)


def customer_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured ``ADDITIONAL_CONTENT_PATHS``."""
    return [base / "prompts" for base in _base_dirs() if (base / "prompts").is_dir()]


def customer_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured ``ADDITIONAL_CONTENT_PATHS``."""
    return [base / "artifacts" for base in _base_dirs() if (base / "artifacts").is_dir()]


def customer_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured ``ADDITIONAL_CONTENT_PATHS``."""
    return [base / "skills" for base in _base_dirs() if (base / "skills").is_dir()]


def customer_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured ``ADDITIONAL_CONTENT_PATHS``."""
    return [base / "knowledge_bases" for base in _base_dirs() if (base / "knowledge_bases").is_dir()]


def customer_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from configured ``ADDITIONAL_CONTENT_PATHS``.

    Customer content may use either ``<base>/entity_resolvers`` for a flat
    extension layout or ``<base>/context/resolvers`` to mirror the framework
    package path. Both are imported for ``@entity_resolver`` side effects.
    """
    roots: list[Path] = []
    for base in _base_dirs():
        for candidate in (base / "entity_resolvers", base / "context" / "resolvers"):
            if candidate.is_dir():
                roots.append(candidate)
    return roots


__all__ = [
    "customer_artifact_roots",
    "customer_entity_resolver_roots",
    "customer_knowledge_base_roots",
    "customer_prompt_roots",
    "customer_skill_roots",
    "resolve_customer_content_roots",
    "validate_customer_content_paths",
]
