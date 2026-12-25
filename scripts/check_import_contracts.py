"""Import contracts between layers (rulebook LAYER-1, LAYER-2, OBS-3; roadmap C23).

Each contract names the modules it constrains (``sources``) and what they must not depend on (``forbidden``). A
violation is one import edge ``source -> target``, where ``source`` is a constrained module and either

- ``target`` is forbidden and ``source`` imports it anywhere, function-level imports included, or
- (``transitive`` contracts) ``target`` lies outside the constrained modules and reaches a forbidden module at import
  time (``scripts/check_cold_imports.py``'s static graph), so importing ``source`` loads it.

Known violations are explicit edges in ``verification/import_contracts_baseline.json``. The baseline only shrinks: a
new edge fails, and an edge that no longer exists fails as stale until ``--update`` drops it. ``--update`` never adds.

    python -m scripts.check_import_contracts            # check (typecheck job, pre-commit)
    python -m scripts.check_import_contracts --update   # drop resolved edges from the baseline
    python -m scripts.check_import_contracts --explain config-is-leaf
"""

from __future__ import annotations

import argparse
import ast
from collections import deque
from collections.abc import Callable
import dataclasses
import json
from pathlib import Path

from scripts.check_cold_imports import build_graph, first_party_modules

_ROOT = Path(__file__).resolve().parents[1]

BASELINE_PATH = _ROOT / "verification" / "import_contracts_baseline.json"


def _under(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


@dataclasses.dataclass(frozen=True)
class ImportContract:
    name: str
    rule: str
    description: str
    fix: str
    sources: tuple[str, ...]
    forbidden: tuple[str, ...]
    source_excludes: tuple[str, ...] = ()
    # Forbidden first-party modules may also be named by exclusion: anything outside these prefixes.
    forbid_all_first_party_except: tuple[str, ...] | None = None
    exact_sources: tuple[str, ...] = ()
    transitive: bool = False

    def constrains(self, module: str) -> bool:
        return module in self.exact_sources or _under(module, self.sources) and not _under(module, self.source_excludes)

    def may_import_forbidden(self, module: str, source: str) -> bool:
        """False when ``source`` cannot hold an import this contract rejects, so it need not be parsed.

        An import names the last part of a forbidden module in full, except from inside that module's own package
        (``from . import x``). Other contracts reject modules they do not list, so any import may break them.
        """
        if self.transitive or self.forbid_all_first_party_except is not None or _under(module, self.forbidden):
            return True
        return any(prefix.rpartition(".")[2] in source for prefix in self.forbidden)

    def forbids(self, module: str, first_party: set[str]) -> bool:
        if _under(module, self.forbidden):
            return True
        if self.forbid_all_first_party_except is not None and module in first_party:
            return not _under(module, self.forbid_all_first_party_except)
        return False


CONTRACTS = (
    ImportContract(
        name="config-is-leaf",
        rule="LAYER-1",
        description="Settings and the import bootstrap form a leaf that loads without the framework.",
        fix="Move the constant config needs into config/ (or a dependency-free leaf it re-exports), and resolve "
        "framework objects where they are used instead of in agentflow_core/config/.",
        sources=("agentflow_core.config",),
        exact_sources=("agentflow_core", "agentflow_core._legacy_names"),
        forbidden=(),
        forbid_all_first_party_except=(
            "agentflow_core.config",
            "agentflow_core._legacy_names",
            "agentflow_core._exports",
        ),
    ),
    ImportContract(
        name="foundation-leaves",
        rule="LAYER-1",
        description="agentflow_core.logging, agentflow_core.security and agentflow_core.utils "
        "never import agentflow_core.database, "
        "directly, lazily or through a module that loads it at import time.",
        fix="Pass the value in (e.g. the tenant id) or read it from a ContextVar owned by the foundation package; "
        "the database layer sets it, the foundation reads it.",
        sources=("agentflow_core.logging", "agentflow_core.security", "agentflow_core.utils"),
        forbidden=("agentflow_core.database",),
        transitive=True,
    ),
    ImportContract(
        name="endpoints-no-sqlalchemy",
        rule="LAYER-2",
        description="agentflow_core/app/endpoints never imports SQLAlchemy or "
        "agentflow_core.database.migration_models; SQL and "
        "transactions live in stores and services.",
        fix="Move the query or transaction into the aggregate's store (or a service) and call it from the endpoint.",
        sources=("agentflow_core.app.endpoints",),
        forbidden=("sqlalchemy", "agentflow_core.database.migration_models"),
    ),
    ImportContract(
        name="observability-vendor-confinement",
        rule="OBS-3",
        description="Only agentflow_core.observability imports the Datadog SDKs (ddtrace, datadog).",
        fix="Call the vendor-neutral interface in agentflow_core.observability (tracing, metrics, llm_observability); "
        "add the capability there if it is missing.",
        sources=(
            "agentflow_core",
            "agents",
            "app",
            "artifacts",
            "config",
            "connection_providers",
            "framework",
            "main",
            "tools",
        ),
        source_excludes=("agentflow_core.observability",),
        forbidden=("ddtrace", "datadog"),
    ),
)
_THIRD_PARTY_TOPS = frozenset(
    prefix.partition(".")[0] for contract in CONTRACTS for prefix in contract.forbidden if "." not in prefix
)


def _resolve(target: str, first_party: set[str]) -> str | None:
    """The deepest first-party module ``target`` names, a contract's third-party top, or None."""
    parts = target.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in first_party:
            return candidate
    return parts[0] if parts[0] in _THIRD_PARTY_TOPS else None


def all_imports(module: str, path: Path, first_party: set[str]) -> dict[str, int]:
    """Every module ``module`` imports anywhere (function bodies and TYPE_CHECKING included), with its first line.

    Empty when no contract on ``module`` can reject any of them.
    """
    source = path.read_text(encoding="utf-8")
    if not any(contract.constrains(module) and contract.may_import_forbidden(module, source) for contract in CONTRACTS):
        return {}
    found: dict[str, int] = {}
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(source, filename=str(path))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: max(0, len(package.split(".")) - node.level + 1)]
                base = ".".join([*anchor, *([base] if base else [])])
            names = [f"{base}.{alias.name}" for alias in node.names] if base else []
        for name in names:
            resolved = _resolve(name, first_party)
            if resolved is not None and resolved != module:
                found.setdefault(resolved, node.lineno)
    return found


def _reaches(graph: dict[str, set[str]], start: str, hit: Callable[[str], bool]) -> bool:
    seen = {start}
    queue = deque([start])
    while queue:
        for target in graph.get(queue.popleft(), ()):
            if target in seen:
                continue
            if hit(target):
                return True
            seen.add(target)
            queue.append(target)
    return False


@dataclasses.dataclass(frozen=True, order=True)
class Violation:
    contract: str
    source: str
    target: str
    path: str
    line: int

    @property
    def edge(self) -> str:
        return f"{self.source} -> {self.target}"


def violations(root: Path = _ROOT) -> list[Violation]:
    modules = first_party_modules(root)
    first_party = set(modules)
    graph = build_graph(modules, root, include_gated=False, keep_tops=_THIRD_PARTY_TOPS)
    imports = {module: all_imports(module, path, first_party) for module, path in modules.items()}
    found: list[Violation] = []
    for contract in CONTRACTS:
        forbidden = lambda module, contract=contract: contract.forbids(module, first_party)  # noqa: E731
        reach_cache: dict[str, bool] = {}
        for source in sorted(module for module in modules if contract.constrains(module)):
            targets = imports[source]
            for target, line in sorted(targets.items()):
                if contract.constrains(target):
                    continue
                bad = forbidden(target)
                if not bad and contract.transitive and target in graph:
                    if target not in reach_cache:
                        reach_cache[target] = _reaches(graph, target, forbidden)
                    bad = reach_cache[target]
                # Report the deepest module only: `import a.b.c` also names a and a.b.
                if bad and not any(other.startswith(target + ".") and forbidden(other) for other in targets):
                    rel = modules[source].relative_to(root).as_posix()
                    found.append(Violation(contract.name, source, target, rel, line))
    return sorted(found)


def load_baseline(path: Path | None = None) -> dict[str, set[str]]:
    path = path or BASELINE_PATH
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {name: set(edges) for name, edges in data["contracts"].items()}


def write_baseline(baseline: dict[str, set[str]], path: Path | None = None) -> None:
    path = path or BASELINE_PATH
    data = {
        "_comment": "Known import-contract violations (scripts/check_import_contracts.py). Shrink-only: fix an edge, "
        "then run --update. Never add edges by hand.",
        "contracts": {contract.name: sorted(baseline.get(contract.name, set())) for contract in CONTRACTS},
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def check_core_paths(modules: dict[str, Path]) -> bool:
    """Keep package layout knowledge in the one module that moves with Core."""
    valid = True
    for path in modules.values():
        if path == _ROOT / "agentflow_core" / "core_paths.py":
            continue
        source = path.read_text(encoding="utf-8")
        if ".parent" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Attribute):
                continue
            climbs = node.attr == "parents" or (
                node.attr == "parent" and isinstance(node.value, ast.Attribute) and node.value.attr == "parent"
            )
            if climbs and any(isinstance(part, ast.Name) and part.id == "__file__" for part in ast.walk(node)):
                print(f"{path}:{node.lineno} Resolve Core folders through agentflow_core.core_paths")
                valid = False
    return valid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true", help="drop baseline edges that no longer occur")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (adds edges)")
    parser.add_argument("--explain", metavar="CONTRACT", help="print a contract's rule and fix")
    args = parser.parse_args(argv)
    by_name = {contract.name: contract for contract in CONTRACTS}

    if args.explain:
        contract = by_name.get(args.explain)
        if contract is None:
            parser.error(f"unknown contract {args.explain!r}; known: {', '.join(by_name)}")
        print(f"{contract.name} ({contract.rule}): {contract.description}\nfix: {contract.fix}")
        return 0

    found = violations()
    current: dict[str, set[str]] = {}
    for violation in found:
        current.setdefault(violation.contract, set()).add(violation.edge)
    if args.regenerate:
        write_baseline(current)
        print(f"import contracts: baseline regenerated with {len(found)} edge(s)")
        return 0
    baseline = load_baseline()
    if args.update:
        write_baseline({name: edges & current.get(name, set()) for name, edges in baseline.items()})

    modules = first_party_modules()
    for folder in ("prompts", "agentflow_core/migrations"):
        for path in (_ROOT / folder).rglob("*.py"):
            modules[str(path.relative_to(_ROOT))] = path
    failed = not check_core_paths(modules)
    for violation in found:
        if violation.edge in baseline.get(violation.contract, set()):
            continue
        failed = True
        contract = by_name[violation.contract]
        print(
            f"{violation.path}:{violation.line} {contract.rule}/{contract.name} "
            f"{violation.source} imports {violation.target}. {contract.fix}"
        )
    if not args.update:
        for name, edges in sorted(baseline.items()):
            for edge in sorted(edges - current.get(name, set())):
                failed = True
                print(f"{BASELINE_PATH.name}: stale {name} edge {edge}; run --update to drop it")
    counts = ", ".join(f"{contract.name} {len(current.get(contract.name, ()))}" for contract in CONTRACTS)
    print(f"import contracts {'FAILED' if failed else 'hold'} (baselined edges: {counts})")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
