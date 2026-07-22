"""Shared, process-local syntax index for repository policy tests."""

from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path

_PYTHON_SOURCE_ROOTS = (
    "agents",
    "app",
    "artifacts",
    "content_packs",
    "demos",
    "framework",
    "tools",
)


@lru_cache(maxsize=1)
def repository_python_trees(repository_root: Path) -> tuple[tuple[Path, ast.Module], ...]:
    """Parse repository-owned Python once for all source-policy assertions."""
    root = repository_root.resolve()
    indexed: list[tuple[Path, ast.Module]] = []
    for source_root in _PYTHON_SOURCE_ROOTS:
        for path in sorted((root / source_root).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            indexed.append((path, tree))
    return tuple(indexed)
