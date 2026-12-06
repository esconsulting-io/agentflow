"""Cold-import gate: every production module must import in a fresh interpreter, in any order (rulebook LAYER-2).

Two PRs can each pass CI and still break ``main`` together by closing an import cycle: ``from a import name`` fails
when ``a`` is only partially initialized, and whether it is depends on which module of the cycle is imported first.
Unit tests catch that only at collection time, after the merge.

Order only matters inside a cycle of module-level imports, so this gate:

1. Builds the static graph of imports that run at import time (module and class bodies, including ``if``/``try``
   blocks; not function bodies and not ``if TYPE_CHECKING:``), and finds its cycles (strongly connected components).
2. Fails when a module joins a cycle that ``verification/import_cycles.json`` does not already list. The baseline
   only shrinks: ``--update`` drops modules that left a cycle; nothing but ``--regenerate`` adds one.
3. Imports ``main`` and every module in a cycle, each in its own fresh interpreter, so every entry order is tried.

    python scripts/check_cold_imports.py               # CI: static cycle ratchet + cold imports
    python scripts/check_cold_imports.py --static-only # cycle ratchet only (fast, pre-commit)
    python scripts/check_cold_imports.py --update      # drop modules that are no longer in a cycle
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "import_cycles.json"
PACKAGES = ("agents", "app", "artifacts", "config", "connection_providers", "content_packs", "framework", "tools")
ENTRYPOINTS = ("main",)
_SKIP_PARTS = frozenset({"__pycache__", "tests"})
_IMPORT_TIMEOUT_SECONDS = 300


def first_party_modules(root: Path = _ROOT) -> dict[str, Path]:
    modules: dict[str, Path] = {name: root / f"{name}.py" for name in ENTRYPOINTS if (root / f"{name}.py").is_file()}
    for package in PACKAGES:
        for path in sorted((root / package).rglob("*.py")):
            relative = path.relative_to(root)
            if _SKIP_PARTS & set(relative.parts):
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


def import_time_edges(module: str, source: str, known: set[str]) -> set[str]:
    """First-party modules that importing ``module`` executes (directly), parents included."""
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
    reached = {parent for target in targets for parent in _with_parents(target) if parent in known}
    return reached - {module}


def _is_package_name(module: str, known: set[str]) -> bool:
    prefix = module + "."
    return any(other.startswith(prefix) for other in known)


def build_graph(modules: dict[str, Path]) -> dict[str, set[str]]:
    known = set(modules)
    return {name: import_time_edges(name, path.read_text(encoding="utf-8"), known) for name, path in modules.items()}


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


# -I ignores PYTHONPATH and user site; the checkout goes first on sys.path so an editable install of another tree
# (a shared venv, CI's site-packages) can never supply the module. The child proves where it imported from.
_CHILD = """
import importlib, pathlib, sys
root = pathlib.Path({root!r}).resolve()
sys.path.insert(0, str(root))
module = importlib.import_module({module!r})
location = module.__file__ or next(iter(module.__path__))
origin = pathlib.Path(location).resolve()
if root not in origin.parents:
    sys.exit(f"{{module.__name__}} imported from {{origin}}, outside the checkout {{root}}")
"""


def cold_import(module: str) -> str | None:
    """Import ``module`` alone in a fresh interpreter from this checkout; return the error tail, or None on success."""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD.format(root=str(_ROOT), module=module)],
            cwd=_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=_IMPORT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {_IMPORT_TIMEOUT_SECONDS}s"
    if result.returncode == 0:
        return None
    return "\n".join(result.stderr.strip().splitlines()[-6:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--static-only", action="store_true", help="only run the import-cycle ratchet")
    parser.add_argument("--update", action="store_true", help="drop modules that are no longer in a cycle")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    parser.add_argument("--jobs", type=int, default=max(2, os.cpu_count() or 2), help="parallel cold imports")
    args = parser.parse_args(argv)

    modules = first_party_modules()
    components = cycles(build_graph(modules))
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

    if not args.static_only:
        targets = sorted({*ENTRYPOINTS, *members} & set(modules))
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(zip(targets, pool.map(cold_import, targets), strict=True))
        broken = [(module, error) for module, error in results if error]
        if broken:
            failed = True
            print(f"Cold import failed for {len(broken)} of {len(targets)} module(s) (each in a fresh interpreter):")
            for module, error in broken:
                print(f"  {module}:")
                print("    " + error.replace("\n", "\n    "))
        else:
            print(f"Cold imports OK: {len(targets)} module(s) (main + every module in a cycle).")

    if failed:
        return 1
    message = f"Import cycles OK: {len(members)} module(s) in {len(components)} baselined cycle(s)."
    if shrinkable and not args.update:
        message += f" {shrinkable} left a cycle: run `python scripts/check_cold_imports.py --update`."
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
