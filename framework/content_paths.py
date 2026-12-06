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
      entity_resolvers/<module>.py

Configured ``AgentFlowExtension.content_root`` directories use the same layout
for additive content loaded after the effective base.

Bundled content packs live under ``content_packs/`` in the repo. Every pack
directory has the same layout as a content root and contributes its mention
definitions, entity resolvers, and prompt blocks unless
``AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED`` is explicitly false. A fork with no
``content_packs/`` directory loads nothing. The framework hardcodes no pack name.

A content root that contains ``context/resolvers/`` is rejected: entity
resolvers live in ``entity_resolvers/``.

This module is the single source of truth for resolving installation base,
bundled pack, and loaded extension paths for each content kind.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import Literal, get_args

from config.settings import (
    AGENTFLOW_BASE_CONTENT_PATHS,
    AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED,
    AGENTFLOW_DEFAULT_CONTENT_ENABLED,
)
from framework import first_party
from framework.content_sources import ContentLayer, ContentSource

ContentKind = Literal["prompts", "artifacts", "skills", "knowledge_bases", "mentions", "entity_resolvers"]
SUPPORTED_CONTENT_SUBDIRS: tuple[ContentKind, ...] = get_args(ContentKind)
_SUPPORTED_CONTENT_SUBDIRS_DESCRIPTION = ", ".join(SUPPORTED_CONTENT_SUBDIRS)

_BUNDLED_CONTENT_KINDS = frozenset({"prompts", "mentions", "entity_resolvers"})


def content_sources(kind: ContentKind, *, framework_root: Path | None) -> tuple[ContentSource, ...]:
    """Ordered installation sources, preserving each kind's supported bundled-pack contract.

    A framework source without a path is code-registered by its consumer. Named
    content keeps the first definition; entity resolver systems remain unique.
    """
    framework_sources = (ContentSource("framework", framework_root),) if AGENTFLOW_DEFAULT_CONTENT_ENABLED else ()
    engine_sources = ()
    if kind == "prompts" and framework_root == Path(__file__).resolve().parents[1] / "prompts":
        from framework.prompts.discovery import (  # noqa: PLC0415  # LAYER-1: cycle via framework.prompts.discovery
            builtin_prompt_root,
        )

        engine_sources = (ContentSource("framework", builtin_prompt_root()),)
    return (
        *(ContentSource("base", root) for root in base_content_roots(kind)),
        *engine_sources,
        *framework_sources,
        *(ContentSource("framework", root) for root in _first_party_content_roots(kind, framework_root)),
        *(
            ContentSource("bundled", root)
            for root in (bundled_pack_content_roots(kind) if kind in _BUNDLED_CONTENT_KINDS else ())
        ),
        *(ContentSource("extension", root) for root in extension_content_roots(kind)),
    )


def _first_party_content_roots(kind: ContentKind, framework_root: Path | None) -> tuple[Path, ...]:
    # Explicit alternate framework roots (e.g. isolated discovery) replace its default contributions too.
    if framework_root != Path(__file__).resolve().parents[1] / kind:
        return ()

    return _roots(first_party.default_content_roots(), kind)


@cache
def _base_content_dirs() -> tuple[Path, ...]:
    """Resolve configured ``AGENTFLOW_BASE_CONTENT_PATHS`` entries once per process.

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


def _bundled_content_pack_dirs() -> tuple[Path, ...]:
    """Return bundled content-pack roots under ``content_packs/`` when enabled.

    Each non-underscore/dot directory under ``content_packs/`` is a pack; a fork
    with no ``content_packs/`` directory loads nothing. Any pack dropped under
    ``content_packs/`` is picked up with no framework code change.
    """
    if not AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED:
        return ()
    packs_dir = Path(__file__).resolve().parents[1] / "content_packs"
    if not packs_dir.is_dir():
        return ()
    return tuple(sorted(p for p in packs_dir.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))))


def _extension_content_dirs() -> tuple[Path, ...]:
    """Return the content roots owned by loaded extension descriptors."""
    from framework.extensions.registry import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.registry
        extension_registry,
    )

    selected_roots = set(first_party.default_content_roots())
    return tuple(root for root in extension_registry.content_roots() if root not in selected_roots)


def _roots(dirs: Iterable[Path], kind: ContentKind) -> tuple[Path, ...]:
    """Return each existing ``<dir>/<kind>`` for the given content-source dirs.

    Raises ``ValueError`` for a content root that keeps entity resolvers in
    ``context/resolvers/`` instead of ``entity_resolvers/``.
    """
    roots: list[Path] = []
    for directory in dirs:
        misplaced_resolvers = directory / "context" / "resolvers"
        if misplaced_resolvers.is_dir():
            raise ValueError(
                f"Content root {directory} contains {misplaced_resolvers}; "
                "rename it to entity_resolvers/ (the only supported entity-resolver folder)"
            )
        if (directory / kind).is_dir():
            roots.append(directory / kind)
    return tuple(roots)


def base_content_roots(kind: ContentKind) -> tuple[Path, ...]:
    """Return ``<base>/<kind>`` for each configured base content root."""
    return _roots(_base_content_dirs(), kind)


def bundled_pack_content_roots(kind: ContentKind) -> tuple[Path, ...]:
    """Return ``<pack>/<kind>`` for each bundled content pack."""
    return _roots(_bundled_content_pack_dirs(), kind)


def extension_content_roots(kind: ContentKind) -> tuple[Path, ...]:
    """Return ``<extension>/<kind>`` for each loaded extension content root."""
    return _roots(_extension_content_dirs(), kind)


__all__ = [
    "ContentKind",
    "ContentLayer",
    "ContentSource",
    "content_sources",
    "SUPPORTED_CONTENT_SUBDIRS",
    "base_content_roots",
    "bundled_pack_content_roots",
    "extension_content_roots",
]
