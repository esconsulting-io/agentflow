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

Configured ``AgentFlowExtension.content_root`` directories use the same layout
for additive content loaded after the effective base.

Bundled content packs live under ``content_packs/`` in the repo. Every pack
directory has the same layout as a content root and contributes its mention
definitions, entity resolvers, and prompt blocks unless
``AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED`` is explicitly false. A fork with no
``content_packs/`` directory loads nothing. The framework hardcodes no pack name.

This module is the single source of truth for resolving installation base and
loaded extension paths for each content kind.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from config.settings import (
    AGENTFLOW_BASE_CONTENT_PATHS,
    AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED,
)

SUPPORTED_CONTENT_SUBDIRS = (
    "prompts",
    "artifacts",
    "skills",
    "knowledge_bases",
    "mentions",
    "entity_resolvers",
    "context/resolvers",
)
_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION = ", ".join(SUPPORTED_CONTENT_SUBDIRS)


def resolve_base_content_roots() -> tuple[Path, ...]:
    """Resolve configured ``AGENTFLOW_BASE_CONTENT_PATHS`` entries.

    Base content defines the installation baseline, so invalid configured
    roots are fatal instead of silently falling back to framework defaults.
    Raises one ``ValueError`` listing every invalid entry.
    """
    roots: list[Path] = []
    problems: list[str] = []
    seen: set[Path] = set()
    for entry in AGENTFLOW_BASE_CONTENT_PATHS:
        path = Path(entry).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        if not path.exists():
            problems.append(f"AGENTFLOW_BASE_CONTENT_PATHS entry does not exist: {path}")
            continue
        if not path.is_dir():
            problems.append(f"AGENTFLOW_BASE_CONTENT_PATHS entry is not a directory: {path}")
            continue
        if not any((path / subdir).is_dir() for subdir in SUPPORTED_CONTENT_SUBDIRS):
            problems.append(
                "AGENTFLOW_BASE_CONTENT_PATHS entry contains no supported content subdirectories "
                f"({_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION}): {path}"
            )
            continue
        roots.append(path)
    if problems:
        raise ValueError("; ".join(problems))
    return tuple(roots)


def resolve_extension_content_roots() -> tuple[Path, ...]:
    """Return the content roots owned by loaded extension descriptors."""
    from framework.extensions.registry import extension_registry

    return extension_registry.content_roots()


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


def _roots(dirs: Iterable[Path], subdir: str) -> list[Path]:
    """Return each existing ``<dir>/<subdir>`` for the given content-source dirs."""
    return [d / subdir for d in dirs if (d / subdir).is_dir()]


def base_prompt_roots() -> list[Path]:
    """Return ``<base>/prompts`` for each configured base content root."""
    return _roots(resolve_base_content_roots(), "prompts")


def bundled_content_pack_prompt_roots() -> list[Path]:
    """Return ``prompts`` roots from bundled content packs."""
    return _roots(_bundled_content_pack_dirs(), "prompts")


def extension_prompt_roots() -> list[Path]:
    """Return ``<extension>/prompts`` for each loaded extension content root."""
    return _roots(resolve_extension_content_roots(), "prompts")


def base_artifact_roots() -> list[Path]:
    """Return ``<base>/artifacts`` for each configured base content root."""
    return _roots(resolve_base_content_roots(), "artifacts")


def extension_artifact_roots() -> list[Path]:
    """Return ``<extension>/artifacts`` for each loaded extension content root."""
    return _roots(resolve_extension_content_roots(), "artifacts")


def base_skill_roots() -> list[Path]:
    """Return ``<base>/skills`` for each configured base content root."""
    return _roots(resolve_base_content_roots(), "skills")


def extension_skill_roots() -> list[Path]:
    """Return ``<extension>/skills`` for each loaded extension content root."""
    return _roots(resolve_extension_content_roots(), "skills")


def base_knowledge_base_roots() -> list[Path]:
    """Return ``<base>/knowledge_bases`` for each configured base content root."""
    return _roots(resolve_base_content_roots(), "knowledge_bases")


def extension_knowledge_base_roots() -> list[Path]:
    """Return ``<extension>/knowledge_bases`` for each loaded extension content root."""
    return _roots(resolve_extension_content_roots(), "knowledge_bases")


def base_mention_roots() -> list[Path]:
    """Return ``<base>/mentions`` for each configured base content root."""
    return _roots(resolve_base_content_roots(), "mentions")


def bundled_content_pack_mention_roots() -> list[Path]:
    """Return ``mentions`` roots from bundled content packs."""
    return _roots(_bundled_content_pack_dirs(), "mentions")


def extension_mention_roots() -> list[Path]:
    """Return ``<extension>/mentions`` for each loaded extension content root."""
    return _roots(resolve_extension_content_roots(), "mentions")


def _entity_resolver_roots(base_dirs: Iterable[Path]) -> list[Path]:
    """Return entity-resolver roots from configured content roots."""
    roots: list[Path] = []
    for base in base_dirs:
        for candidate in (base / "entity_resolvers", base / "context" / "resolvers"):
            if candidate.is_dir():
                roots.append(candidate)
    return roots


def base_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from configured base content roots."""
    return _entity_resolver_roots(resolve_base_content_roots())


def bundled_content_pack_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from bundled content packs."""
    return _entity_resolver_roots(_bundled_content_pack_dirs())


def extension_entity_resolver_roots() -> list[Path]:
    """Return entity-resolver roots from configured extension content roots."""
    return _entity_resolver_roots(resolve_extension_content_roots())


__all__ = [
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
    "SUPPORTED_CONTENT_SUBDIRS",
]
