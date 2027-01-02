"""LAYER-1/framework-layers and LAYER-1/framework-mutual-pairs: the layer contract inside framework/ (CQ-108).

A framework *unit* is a direct child of ``framework/``: a subpackage (``agentflow_core.database``) or a top-level module
(``agentflow_core.cancellation``). Each unit sits in one tier of ``TIERS``, lowest first. A
unit may import units in its own
tier or below; importing a unit in a higher tier is an upward edge. Every import counts: module level, inside a
function (the PLC0415 kind that hides cycles) and under ``TYPE_CHECKING``.

- ``LAYER-1/framework-layers`` keys on the unit edge (``agentflow_core.database ->
agentflow_core.services``) and counts the
  modules of the lower unit that import the higher one.
- ``LAYER-1/framework-mutual-pairs`` keys on each pair of units that import each other, in any tiers
  (``agentflow_core.budget <-> agentflow_core.services``).

Both are shrink-only and reject stale entries: once an edge or pair is gone, ``make rules-update`` must drop it before
the branch merges, so the room it held cannot be spent again.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

LAYERS_ID = "LAYER-1/framework-layers"
PAIRS_ID = "LAYER-1/framework-mutual-pairs"

FRAMEWORK = Scope(include=("agentflow_core/**",), exclude=("**/__pycache__/**",))

# Lowest tier first. A unit not named here is in "domain". Within a tier, imports go either way; the mutual-pair rule
# still counts cycles between two units of the same tier.
TIERS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "foundation",
        frozenset(
            {
                "_legacy_names",
                "_migration_imports",
                "agent_configuration_errors",
                "agent_request_options",
                "base_client",
                "cancellation",
                "channels",
                "content_frontmatter",
                "content_layout",
                "content_paths",
                "content_sources",
                "core_paths",
                "context_usage",
                "conversation_scope",
                "conversation_visibility",
                "database_endpoint",
                "domain_errors",
                "exceptions",
                "execution_contract",
                "icons",
                "listing_cursor",
                "logging",
                "observability",
                "personalization",
                "security",
                "spreadsheets",
                "tenant_scope",
                "ui_icon_contract",
                "utils",
                "workflow_output",
            }
        ),
    ),
    ("primitives", frozenset({"identity", "plugins"})),
    ("database", frozenset({"database"})),
    ("domain", frozenset()),
    ("services", frozenset({"services"})),
    (
        "orchestration",
        frozenset(
            {
                "_exports",
                "agent_mcp",
                "agents",
                "bootstrap",
                "chat_runs",
                "cli",
                "decision_requests",
                "decorators",
                "extensions",
                "first_party",
                "integrations",
                "knowledge_bases",
                "mcp",
                "slack",
                "teams",
                "tenant_discovery",
                "tools",
                "workers",
            }
        ),
    ),
)
_DEFAULT_TIER = "domain"
_TIER_INDEX = {name: index for index, (name, _units) in enumerate(TIERS)}
_UNIT_TIER = {unit: name for name, units in TIERS for unit in units}


def tier_of(unit: str) -> str:
    return _UNIT_TIER.get(unit, _DEFAULT_TIER)


def _module_name(path: str) -> str:
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _unit(module: str, units: set[str]) -> str | None:
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != "agentflow_core" or parts[1] not in units:
        return None
    return parts[1]


def _imported(module: str, path: str, tree: ast.Module) -> Iterator[tuple[str, int]]:
    """``(dotted name, line)`` for every import in the file, relative imports resolved."""
    package = module if path.endswith("__init__.py") else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: max(0, len(package.split(".")) - node.level + 1)]
                base = ".".join([*anchor, *([base] if base else [])])
            if base == "agentflow_core":  # `from framework import agents` names the unit in the alias
                for alias in node.names:
                    yield f"agentflow_core.{alias.name}", node.lineno
            elif base:
                yield base, node.lineno


def unit_edges(repo: Repo) -> dict[tuple[str, str], dict[str, int]]:
    """Per ``(source unit, target unit)``: each importing module's path and its first importing line."""
    paths = repo.files(FRAMEWORK)
    units = {
        path.split("/")[1].removesuffix(".py")
        for path in paths
        if path.count("/") >= 1
        and path.split("/")[1]
        not in {"__init__.py", "app", "config", "main.py", "migrations", "scripts", "bundled", "sandbox"}
    }
    edges: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    for path in paths:
        module = _module_name(path)
        source = _unit(module, units)
        if source is None:
            continue
        for name, line in _imported(module, path, repo.source(path).tree):
            target = _unit(name, units)
            if target is None or target == source:
                continue
            sites = edges[(source, target)]
            sites[path] = min(line, sites.get(path, line))
    return edges


def _layers(repo: Repo) -> Iterator[Finding]:
    for (source, target), sites in sorted(unit_edges(repo).items()):
        low, high = tier_of(source), tier_of(target)
        if _TIER_INDEX[low] >= _TIER_INDEX[high]:
            continue
        key = f"agentflow_core.{source} -> agentflow_core.{target}"
        for path, line in sorted(sites.items()):
            yield Finding(
                LAYERS_ID,
                path,
                line,
                f"agentflow_core.{source} ({low}) imports agentflow_core.{target} ({high}), a higher tier",
                key=key,
            )


def _pairs(repo: Repo) -> Iterator[Finding]:
    edges = unit_edges(repo)
    for (source, target), sites in sorted(edges.items()):
        if source >= target or (target, source) not in edges:
            continue
        path, line = min(sites.items())
        back_path, back_line = min(edges[(target, source)].items())
        yield Finding(
            PAIRS_ID,
            path,
            line,
            f"agentflow_core.{source} and agentflow_core.{target} import each other "
            f"({len(sites)} module(s) one way, {len(edges[(target, source)])} back, e.g. {back_path}:{back_line})",
            key=f"agentflow_core.{source} <-> agentflow_core.{target}",
        )


_TIER_DOC = "; ".join(f"{name}: {', '.join(sorted(units)) or 'every other unit'}" for name, units in TIERS)

RULES = [
    Rule(
        id=LAYERS_ID,
        title="framework unit imports a higher layer",
        detector=Script(_layers),
        mode="block",
        scope=FRAMEWORK,
        waivers="none",
        stale="error",
        fix=(
            "Depend downward only. Move the shared type, constant or error the lower unit needs into the lower unit "
            "(or a foundation module), or have the higher unit pass in a callable or register a hook at startup. "
            f"Tiers, lowest first: {_TIER_DOC}."
        ),
        example="agentflow_core/security/__init__.py:1",
        rationale=(
            "Upward imports, usually hidden inside functions, make every framework package depend on every other: "
            "nothing can be tested, loaded or reasoned about alone, and import cycles surface at run time."
        ),
    ),
    Rule(
        id=PAIRS_ID,
        title="two framework units import each other",
        detector=Script(_pairs),
        mode="block",
        scope=FRAMEWORK,
        waivers="none",
        stale="error",
        fix=(
            "Break the cycle on its thinner side: move what the lower unit borrows (a type, constant, error or pure "
            "helper) down into it, or invert the call (the caller passes a callable, or registers a hook at startup)."
        ),
        example="agentflow_core/security/__init__.py:1",
        rationale="A mutual dependency makes two packages one package with two names; neither can change alone.",
    ),
]
