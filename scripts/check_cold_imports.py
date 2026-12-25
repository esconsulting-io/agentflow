"""Cold-import gate: every production module must import in a fresh interpreter, in any order (rulebook LAYER-2).

Two PRs can each pass CI and still break ``main`` together by closing an import cycle: ``from a import name`` fails
when ``a`` is only partially initialized, and whether it is depends on which module of the cycle is imported first.
Unit tests catch that only at collection time, after the merge.

This gate:

1. Builds the static graph of imports that run at import time (module and class bodies, including ``if``/``try``
   blocks; not function bodies and not ``if TYPE_CHECKING:``), plus the files a module execs by path while it is
   being imported (``DYNAMIC_IMPORTERS``: prompt discovery runs every dynamic ``PROMPT.py``), and finds its cycles
   (strongly connected components).
2. Fails when a module joins a cycle that ``verification/import_cycles.json`` does not already list. The baseline
   only shrinks: ``--update`` drops modules that left a cycle; nothing but ``--regenerate`` adds one.
3. Checks the layer contracts (``LAYER_CONTRACTS``) on the same graph: modules of one layer must not depend at
   import time, directly or transitively, on another (framework/ and app/ never load bundled content).
4. Imports every production module alone, with no first-party module loaded, so every entry order into every cycle
   is tried, including cycles the static graph cannot see. ``scripts/cold_import_worker.py`` preloads only
   third-party packages and forks once per module, which keeps the cost down; it strips editable installs of
   other trees and proves each first-party module came from this checkout.

    python scripts/check_cold_imports.py               # static cycle ratchet + every module cold
    python scripts/check_cold_imports.py --shard 2/4    # the second of four slices (split a slow local run)
    python scripts/check_cold_imports.py --scope cycles # cold-import only main and the cycle members
    python scripts/check_cold_imports.py --static-only # cycle ratchet + layer contracts (fast, pre-commit)
    python scripts/check_cold_imports.py --update      # drop modules that are no longer in a cycle
"""

from __future__ import annotations

import argparse
import ast
from collections import deque
import dataclasses
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import subprocess
import sys
import time

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "import_cycles.json"
PACKAGES = (
    "agentflow_core",
    "agents",
    "app",
    "artifacts",
    "config",
    "connection_providers",
    "content_packs",
    "framework",
    "tools",
)
ENTRYPOINTS = ("main",)
_SKIP_PARTS = frozenset({"__pycache__", "tests", "scripts", "migrations"})
_IMPORT_TIMEOUT_SECONDS = 300
# Modules that only run inside a host which sets up their context first. They stay in the cycle graph; they are not
# cold-imported alone because they fail by design outside that host. Each pattern needs its reason.
HOST_RUN_MODULES: dict[str, str] = {
    "agentflow_core.migrations.*": "Frozen migration code requires the Alembic environment",
    "agentflow_core.extensions.alembic.env": "Alembic's env script: requires Alembic context.config",
    "agentflow_core.bundled.connection_providers.*.tools": (
        "agentflow_core.tools.connection_providers imports a provider's tools only after registering its manifest, "
        "which their Connection(...) requirements look up at import time"
    ),
}


def first_party_modules(root: Path = _ROOT) -> dict[str, Path]:
    modules: dict[str, Path] = {name: root / f"{name}.py" for name in ENTRYPOINTS if (root / f"{name}.py").is_file()}
    for package in PACKAGES:
        for path in sorted((root / package).rglob("*.py")):
            relative = path.relative_to(root)
            if _SKIP_PARTS & set(relative.parts) or relative.is_relative_to("agentflow_core/bundled/prompts"):
                continue
            parts = relative.with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if all(part.isidentifier() for part in parts):
                modules[".".join(parts)] = path
    return modules


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _import_time_statements(body: list[ast.stmt]):
    """Yield the statements that run when the module is imported."""
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            yield from _import_time_statements(node.orelse)
            continue
        yield node
        for field in ("body", "orelse", "finalbody"):
            yield from _import_time_statements(getattr(node, field, []) or [])
        for handler in getattr(node, "handlers", []) or []:
            yield from _import_time_statements(handler.body)
        for case in getattr(node, "cases", []) or []:
            yield from _import_time_statements(case.body)


def _with_parents(module: str) -> list[str]:
    parts = module.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def import_time_edges(module: str, source: str, known: set[str], keep_tops: frozenset[str] = frozenset()) -> set[str]:
    """First-party modules that importing ``module`` executes (directly), parents included.

    A target under one of ``keep_tops`` that is not a scanned module (a namespace package, or a package outside
    ``PACKAGES``) is kept by its matching prefix, so layer contracts see imports of it.
    """
    targets: set[str] = set()
    package = module if module in known and _is_package_name(module, known) else module.rpartition(".")[0]
    for node in _import_time_statements(ast.parse(source).body):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: max(0, len(package.split(".")) - node.level + 1)]
                base = ".".join([*anchor, *([base] if base else [])])
            if base:
                targets.add(base)
                targets.update(f"{base}.{alias.name}" for alias in node.names)
    reached = {
        parent for target in targets for parent in _with_parents(target) if parent in known or parent in keep_tops
    }
    return reached - {module}


def _is_package_name(module: str, known: set[str]) -> bool:
    prefix = module + "."
    return any(other.startswith(prefix) for other in known)


# Modules that execute other first-party files by path while they are being imported. The static graph cannot see
# those imports, so each such file counts as an import-time edge of its loader (a cycle through it is a real cycle).
# agentflow_core.prompts.blocks runs prompt discovery at import time, which execs every dynamic PROMPT.py it finds.
DYNAMIC_IMPORTERS: dict[str, tuple[str, ...]] = {
    "agentflow_core.prompts.blocks": (
        "agentflow_core/prompts/builtins/dynamic/*/PROMPT.py",
        "agentflow_core/bundled/prompts/dynamic/*/PROMPT.py",
        "agentflow_core/bundled/content_packs/*/prompts/dynamic/*/PROMPT.py",
    ),
}


# Of those, the bundled-content files are discovered only when bundled content is enabled
# (AGENTFLOW_DEFAULT_CONTENT_ENABLED, AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED). Cycles count them; layer contracts,
# which describe an installation with bundled content off, do not.
CONTENT_GATED_PATTERNS = frozenset(
    {
        "agentflow_core/bundled/prompts/dynamic/*/PROMPT.py",
        "agentflow_core/bundled/content_packs/*/prompts/dynamic/*/PROMPT.py",
    }
)


def dynamically_imported_files(loader: str, root: Path = _ROOT, *, include_gated: bool = True) -> list[Path]:
    """Files ``loader`` execs at import time; discovery skips folders whose name starts with ``_`` or ``.``."""
    return [
        path
        for pattern in DYNAMIC_IMPORTERS.get(loader, ())
        if include_gated or pattern not in CONTENT_GATED_PATTERNS
        for path in sorted(root.glob(pattern))
        if not path.parent.name.startswith(("_", "."))
    ]


def build_graph(
    modules: dict[str, Path],
    root: Path = _ROOT,
    *,
    include_gated: bool = True,
    keep_tops: frozenset[str] = frozenset(),
) -> dict[str, set[str]]:
    known = set(modules)
    graph = {
        name: import_time_edges(name, path.read_text(encoding="utf-8"), known, keep_tops)
        for name, path in modules.items()
    }
    by_path = {path.resolve(): name for name, path in modules.items()}
    for loader in DYNAMIC_IMPORTERS:
        if loader not in graph:
            continue
        for path in dynamically_imported_files(loader, root, include_gated=include_gated):
            module = by_path.get(path.resolve())
            if module is not None:
                graph[loader].add(module)
            else:  # a file outside the scanned packages: its imports run as the loader's own
                graph[loader] |= import_time_edges(loader, path.read_text(encoding="utf-8"), known, keep_tops)
    return graph


def cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components with more than one module (or a self-import), each sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[list[str]] = []
    counter = 0
    for root in sorted(graph):
        if root in index:
            continue
        # Iterative Tarjan: (node, iterator over successors).
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, successors = work[-1]
            advanced = False
            for successor in successors:
                if successor not in index:
                    index[successor] = low[successor] = counter
                    counter += 1
                    stack.append(successor)
                    on_stack.add(successor)
                    work.append((successor, iter(sorted(graph.get(successor, ())))))
                    advanced = True
                    break
                if successor in on_stack:
                    low[node] = min(low[node], index[successor])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1 or node in graph.get(node, ()):
                    found.append(sorted(component))
    return sorted(found)


@dataclasses.dataclass(frozen=True)
class LayerContract:
    """Modules under ``sources`` must not import, at import time and transitively, anything under ``forbidden``.

    ``exceptions`` names source modules that may, each with its reason. An exception covers that module as a start
    only: another module that imports it still breaks the contract. An exception that no longer reaches a forbidden
    module is stale and fails, so the list only shrinks.
    """

    name: str
    sources: tuple[str, ...]
    forbidden: tuple[str, ...]
    exceptions: dict[str, str] = dataclasses.field(default_factory=dict)


# Layer contracts (rulebook LAYER-2; the first import-linter-style contracts). Static and cheap, so they run with
# --static-only in the lint job and pre-commit. tests/integration/test_application_composition.py proves the same
# boundary at runtime, lifespan included.
LAYER_CONTRACTS = (
    LayerContract(
        name="agentflow_core/app load no bundled content",
        sources=("framework", "app"),
        forbidden=(
            "agentflow_core.bundled",
            "agentflow_core.migrations",
            "agents",
            "tools",
            "artifacts",
            "prompts",
            "migrations",
        ),
        exceptions={
            "agentflow_core.extensions.alembic.env": (
                "Alembic's env script for the bundled migration history; runs only under alembic, never in the app "
                "(rule LAYER-1/bundled-content baselines no edge for it)"
            ),
        },
    ),
)


def _top(module: str) -> str:
    """Classify canonical names by architectural layer, including synthetic fixture graphs."""
    if module == "agentflow_core" or module.startswith("agentflow_core."):
        child = module.partition(".")[2].partition(".")[0]
        if child == "bundled":
            return "agentflow_core.bundled"
        if child in {"app", "config", "scripts", "main", "sandbox", "migrations"}:
            return child
        return "framework"
    return module.partition(".")[0]


def contract_violations(graph: dict[str, set[str]], contract: LayerContract) -> tuple[list[list[str]], list[str]]:
    """Shortest import chain from each offending source module to a forbidden module, and stale exceptions."""
    chains: list[list[str]] = []
    exempt_hits: set[str] = set()
    for start in sorted(module for module in graph if _top(module) in contract.sources):
        parent: dict[str, str | None] = {start: None}
        queue = deque([start])
        hit = None
        while queue and hit is None:
            module = queue.popleft()
            for target in sorted(graph.get(module, ())):
                if target in parent:
                    continue
                parent[target] = module
                if _top(target) in contract.forbidden or target in contract.forbidden:
                    hit = target
                    break
                queue.append(target)
        if hit is None:
            continue
        if start in contract.exceptions:
            exempt_hits.add(start)
            continue
        chain = [hit]
        while (previous := parent[chain[-1]]) is not None:
            chain.append(previous)
        chains.append(list(reversed(chain)))
    return chains, sorted(set(contract.exceptions) - exempt_hits)


def check_layer_contracts(modules: dict[str, Path], root: Path = _ROOT) -> bool:
    """Print every broken contract; return whether all hold."""
    forbidden = frozenset(top for contract in LAYER_CONTRACTS for top in contract.forbidden)
    graph = build_graph(modules, root, include_gated=False, keep_tops=forbidden)
    ok = True
    for contract in LAYER_CONTRACTS:
        chains, stale = contract_violations(graph, contract)
        # One hoist breaks every module above it, so report each offending import once, with its shortest chain.
        by_edge: dict[tuple[str, str], list[list[str]]] = {}
        for chain in chains:
            by_edge.setdefault((chain[-2], chain[-1]), []).append(chain)
        for (source, target), found in sorted(by_edge.items()):
            ok = False
            example = min(found, key=len)
            print(
                f"Layer contract broken ({contract.name}): {source} imports {target} at import time, "
                f"so {len(found)} module(s) load it, e.g. {' -> '.join(example)}"
            )
        if chains:
            print(
                "Fix: import the content lazily where it is used, or register it through an extension or content "
                "package so the engine never imports it by name."
            )
        for module in stale:
            ok = False
            print(f"Stale layer-contract exception ({contract.name}): {module} no longer needs it; remove it.")
    return ok


def load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    return set(json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["modules_in_cycles"])


def write_baseline(members: set[str]) -> None:
    payload = {
        "_comment": (
            "Modules already in an import cycle (rulebook LAYER-2). Shrink-only: "
            "`python scripts/check_cold_imports.py --update` drops modules that left a cycle. Never add one by hand."
        ),
        "modules_in_cycles": sorted(members),
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


_WORKER = _ROOT / "scripts" / "cold_import_worker.py"


def is_host_run(module: str) -> bool:
    return any(fnmatchcase(module, pattern) for pattern in HOST_RUN_MODULES)


def _worker_env() -> dict[str, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if sys.platform == "darwin":
        env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"  # the worker forks after importing third-party code
    return env


def start_worker() -> subprocess.Popen[str]:
    """Start the process every cold import forks from (``-I``: no PYTHONPATH, no user site; editable finders stripped).

    It loads the third-party packages at once and then waits for ``cold_import_all`` to send it the modules.
    """
    return subprocess.Popen(
        [sys.executable, "-I", str(_WORKER), str(_ROOT)],
        cwd=_ROOT,
        env=_worker_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def cold_import_all(worker: subprocess.Popen[str], modules: list[str], jobs: int) -> dict[str, str | None]:
    """Import each module alone with no first-party module loaded; map module -> error tail, or None on success."""
    try:
        stdout, stderr = worker.communicate(
            json.dumps({"modules": modules, "jobs": jobs}), timeout=_IMPORT_TIMEOUT_SECONDS * max(1, len(modules))
        )
    except subprocess.TimeoutExpired:
        worker.kill()
        raise
    outcomes: dict[str, str | None] = {}
    for line in stdout.splitlines():
        if not line.startswith("{"):
            continue
        record = json.loads(line)
        if "fatal" in record:
            raise RuntimeError(f"cold-import worker failed: {record['fatal']}")
        if "removed" in record:
            if record["removed"]:
                print(f"Ignored editable installs of another tree: {', '.join(sorted(record['removed']))}")
            print(f"Third-party packages loaded in {record['preload_seconds']}s.")
        if "module" in record:
            outcomes[record["module"]] = record["error"]
    missing = [module for module in modules if module not in outcomes]
    if missing:
        tail = "\n".join(stderr.strip().splitlines()[-6:])
        raise RuntimeError(f"cold-import worker exited {worker.returncode} before {missing[0]}:\n{tail}")
    return outcomes


def largest_first(modules: list[str], graph: dict[str, set[str]]) -> list[str]:
    """``modules`` ordered by how many modules importing each one loads, so no long import is left for the end."""

    def loaded(module: str) -> int:
        seen = {module}
        queue = [module]
        while queue:
            found = graph.get(queue.pop(), set()) - seen
            seen |= found
            queue.extend(found)
        return len(seen)

    return sorted(modules, key=loaded, reverse=True)


def _shard(value: str) -> tuple[int, int]:
    index, _, count = value.partition("/")
    if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
        raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, got {value!r}")
    return int(index), int(count)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--static-only", action="store_true", help="only run the import-cycle ratchet")
    parser.add_argument("--update", action="store_true", help="drop modules that are no longer in a cycle")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    parser.add_argument("--jobs", type=int, default=max(2, os.cpu_count() or 2), help="cold imports to run at once")
    parser.add_argument(
        "--scope",
        choices=("all", "cycles"),
        default="all",
        help="cold-import every production module (default) or only main and the baselined cycle members",
    )
    parser.add_argument(
        "--shard",
        type=_shard,
        default=(1, 1),
        metavar="K/N",
        help="cold-import only the K-th of N interleaved slices of the targets (CI matrix)",
    )
    args = parser.parse_args(argv)

    modules = first_party_modules()
    worker = None if args.static_only or args.regenerate else start_worker()
    graph = build_graph(modules)
    components = cycles(graph)
    members = {member for component in components for member in component}
    baseline = load_baseline()

    if args.regenerate:
        write_baseline(members)
        print(f"Wrote {BASELINE_PATH.relative_to(_ROOT)}: {len(members)} modules in {len(components)} cycles.")
        return 0
    if args.update:
        kept = baseline & members
        write_baseline(kept)
        print(f"Dropped {len(baseline - kept)} modules that left a cycle.")

    failed = False
    joined = sorted(members - baseline)
    if joined:
        failed = True
        print("New import cycle (LAYER-2): these modules joined a cycle of import-time imports.")
        print("Fix: break the cycle (move the shared name to a leaf module, or import the module, not the name).")
        for component in components:
            if set(component) & set(joined):
                print("  cycle: " + " <-> ".join(component))
                print("    new: " + ", ".join(sorted(set(component) & set(joined))))
    shrinkable = len(baseline - members)
    if not check_layer_contracts(modules):
        failed = True

    if worker is not None:
        scope = set(modules) if args.scope == "all" else {"agentflow_core.main", *ENTRYPOINTS, *members} & set(modules)
        index, count = args.shard
        targets = sorted(module for module in scope if not is_host_run(module))[index - 1 :: count]
        started = time.monotonic()
        outcomes = cold_import_all(worker, largest_first(targets, graph), args.jobs)
        broken = [(module, outcomes[module]) for module in targets if outcomes[module]]
        if broken:
            failed = True
            print(f"Cold import failed for {len(broken)} of {len(targets)} module(s) (each in a fresh interpreter):")
            for module, error in broken:
                print(f"  {module}:")
                print("    " + error.replace("\n", "\n    "))
        else:
            print(f"Cold imports OK: {len(targets)} module(s), {args.scope} scope, shard {index}/{count}.")
        print(f"Cold imports took {time.monotonic() - started:.0f}s with {args.jobs} at once.")

    if failed:
        return 1
    message = (
        f"Import cycles OK: {len(members)} module(s) in {len(components)} baselined cycle(s). "
        f"{len(LAYER_CONTRACTS)} layer contract(s) hold."
    )
    if shrinkable and not args.update:
        message += f" {shrinkable} left a cycle: run `python scripts/check_cold_imports.py --update`."
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
