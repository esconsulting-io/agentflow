"""LAYER-1 import layering: framework/ and tools/ never reach app/, and framework/ never imports bundled content.

Ported from ``scripts/check_import_layering.py`` (AF001, AF006, AF007). Both rules read the same graph: every
first-party package (a top-level directory with an ``__init__.py``, ``tests`` excluded) and every import in its
modules, function-level imports and ``importlib.import_module("literal")`` included. An import of ``a.b.c`` also
reaches ``a.b`` and ``a``, the packages Python initialises on the way.

- ``LAYER-1/app-dependency`` (was AF001): no module under ``framework/`` or ``tools/`` reaches a module under ``app/``,
  directly or transitively. One finding per ``app`` module reached, with the shortest chain.
- ``LAYER-1/bundled-content`` (was AF006/AF007): a ``framework.*`` module imports no bundled content (``agents``,
  ``tools``, ``artifacts``, ``prompts``, ``migrations``) directly. One finding per ``source -> target`` edge, keyed on
  the edge; the remaining legacy edges are counted in ``verification/rules_baseline.json`` with their reviewed reason
  in ``REASONS`` below. A resolved edge leaves the baseline through ``make rules-update``.

``scripts/check_cold_imports.py`` (rule ``LAYER-1/cold-imports``) checks the transitive, import-time form of the same
content contract.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Iterator
from pathlib import Path

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

APP_ID = "LAYER-1/app-dependency"
CONTENT_ID = "LAYER-1/bundled-content"
LOWER_LAYERS = ("framework", "tools")
APP_LAYER = "app"
CONTENT_LAYERS = frozenset({"agents", "tools", "artifacts", "prompts", "migrations"})

# Why each baselined content edge still exists. Reviewed by a Core owner; an edge leaves when it is resolved.
REASONS: dict[str, str] = {
    "framework.first_party.brand.website -> tools.research.search_web": (
        "first-party module loaded only when AGENTFLOW_FIRST_PARTY_MODULES names it; reuses the bundled web-search tool"
    ),
    "framework.first_party.model_council.tool -> tools.internal._model_panel_artifacts": (
        "first-party module loaded only when AGENTFLOW_FIRST_PARTY_MODULES names framework.first_party.model_council"
    ),
}


def first_party_modules(root: Path) -> dict[str, str]:
    """Dotted module name -> repo-relative path, for every module of every first-party package but ``tests``."""
    modules: dict[str, str] = {}
    for package_init in sorted(root.glob("*/__init__.py")):
        package_root = package_init.parent
        if package_root.name == "tests":
            continue
        for path in package_root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            parts = path.relative_to(root).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modules[".".join(parts)] = path.relative_to(root).as_posix()
    return modules


def _with_parent_packages(module: str) -> list[str]:
    parts = module.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def imported_modules(repo: Repo, module: str, path: str, known: dict[str, str]) -> dict[str, int]:
    """First-party modules ``module`` imports, each with the first line that reaches it."""
    targets: dict[str, int] = {}

    def add(target: str, line: int) -> None:
        if target not in targets or line < targets[target]:
            targets[target] = line

    for node in repo.source(path).nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name, node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            add(node.module, node.lineno)
            for alias in node.names:
                add(f"{node.module}.{alias.name}", node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            add(node.args[0].value, node.lineno)
    reached: dict[str, int] = {}
    for target, line in targets.items():
        for candidate in _with_parent_packages(target):
            if candidate in known and candidate != module and (candidate not in reached or line < reached[candidate]):
                reached[candidate] = line
    return reached


def app_layer_chains(repo: Repo) -> Iterator[tuple[list[str], str, int]]:
    """Shortest chain from a lower-layer module to each ``app`` module it reaches, with the last edge's location."""
    known = first_party_modules(repo.root)
    edges = {module: imported_modules(repo, module, path, known) for module, path in known.items()}
    starts = [module for module in known if module.split(".")[0] in LOWER_LAYERS]
    parent: dict[str, str | None] = dict.fromkeys(starts)
    queue = deque(starts)
    reached_app: list[str] = []
    while queue:
        module = queue.popleft()
        if module.split(".")[0] == APP_LAYER:
            reached_app.append(module)
            continue
        for target in sorted(edges[module]):
            if target not in parent:
                parent[target] = module
                queue.append(target)
    for module in sorted(reached_app):
        chain = [module]
        while (previous := parent[chain[-1]]) is not None:
            chain.append(previous)
        chain.reverse()
        importer = chain[-2] if len(chain) > 1 else chain[-1]
        yield chain, known[importer], edges[importer].get(module, 0)


def content_layer_edges(repo: Repo) -> Iterator[tuple[str, str, str, int]]:
    """``(source, target, path, line)`` for each framework module's most specific direct import of bundled content."""
    known = first_party_modules(repo.root)
    for module, path in known.items():
        if not module.startswith("framework."):
            continue
        reached = imported_modules(repo, module, path, known)
        targets = {target for target in reached if target.split(".")[0] in CONTENT_LAYERS}
        for target in sorted(targets):
            if not any(other.startswith(target + ".") for other in targets):
                yield module, target, path, reached[target]


def _app_dependency(repo: Repo) -> Iterator[Finding]:
    for chain, path, line in app_layer_chains(repo):
        yield Finding(APP_ID, path, line, " -> ".join(chain), key=chain[-1])


def _bundled_content(repo: Repo) -> Iterator[Finding]:
    for source, target, path, line in content_layer_edges(repo):
        edge = f"{source} -> {target}"
        yield Finding(CONTENT_ID, path, line, f"{edge} imports bundled content", key=edge)


_SCOPE = Scope(include=("*/**",), exclude=("tests/**", "**/__pycache__/**"))

RULES = [
    Rule(
        id=APP_ID,
        title="framework/ or tools/ depends on app/",
        detector=Script(_app_dependency),
        waivers="none",
        scope=_SCOPE,
        fix=(
            "Move the shared logic below app/ (framework/ or a leaf module), and register app-owned worker entry "
            "points in app/job_runtimes.py instead of importing them from below."
        ),
        example="app/job_runtimes.py",
        rationale=(
            "Dependencies point down. app/ is the composition root; a lower layer that reaches it, even through a "
            "function-level import, drags the HTTP layer into workers, tools and extensions and closes cycles."
        ),
    ),
    Rule(
        id=CONTENT_ID,
        title="reusable framework code imports bundled content",
        detector=Script(_bundled_content),
        mode="ratchet",
        waivers="none",
        scope=_SCOPE,
        fix=(
            "Compose content through the declared registries and package sources (decorators, content roots, "
            "extensions) so framework/ never imports agents/, tools/, artifacts/, prompts/ or migrations/ by name."
        ),
        example="framework/tools/registry.py",
        rationale=(
            "framework/ is the reusable engine; bundled content is one deployment's choice. An engine that imports "
            "content by name cannot run without it, and an extension cannot replace it."
        ),
    ),
]
