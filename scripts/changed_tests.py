"""Find the test modules related to the files changed against a base ref.

``make test-changed`` uses this for what its recorded test map does not know (``scripts/local_tests/selection.py``),
and for everything when it has no usable map.

A test module is related when it changed, when it imports a changed first-party module directly or through other
first-party modules, or when a ``conftest.py`` above it changed or imports changed test-side code (``tests/``).
The import graph is static and counts every import, including ones inside functions, so it over-selects rather than
misses. Changes outside Python source map only to explicit subprocess tests. The full suites cover them in CI.

Module discovery follows ``scripts/check_cold_imports.py``; ``tests/`` and ``scripts/`` are added because tests
import both.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
import pickle
import subprocess

from scripts import mutation_gate
from scripts.check_cold_imports import first_party_modules

ROOT = Path(__file__).resolve().parents[1]


def changed_files(base: str, root: Path = ROOT) -> list[str]:
    """Files changed since the merge base with ``base``, plus uncommitted and untracked changes."""

    def git(*args: str) -> list[str]:
        result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
        return [line for line in result.stdout.splitlines() if line]

    merge_base = git("merge-base", base, "HEAD")[0]
    files = set(git("diff", "--no-renames", "--name-only", merge_base))
    files.update(git("ls-files", "--others", "--exclude-standard"))
    return sorted(files)


def _modules(root: Path) -> dict[str, Path]:
    modules = first_party_modules(root)
    for package in ("tests", "scripts"):
        for path in sorted((root / package).rglob("*.py")):
            parts = path.relative_to(root).with_suffix("").parts
            if "__pycache__" in parts:
                continue
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if all(part.isidentifier() for part in parts):
                modules[".".join(parts)] = path
    return modules


def _import_targets(module: str, path: Path) -> set[str]:
    """Every dotted name ``module`` imports anywhere in its body, with its parent packages."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    targets: set[str] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    for node in ast.walk(tree):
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
    return with_parents(targets)


def with_parents(targets: set[str]) -> set[str]:
    """``targets`` and the packages above them, which importing them loads too."""
    reached = set()
    for target in targets:
        parts = target.split(".")
        reached.update(".".join(parts[: index + 1]) for index in range(len(parts)))
    return reached


def _all_import_targets(modules: dict[str, Path], cache: Path | None) -> dict[str, set[str]]:
    """``_import_targets`` of every module. ``cache`` keeps the result of files whose size and time are unchanged."""
    known: dict[str, tuple[tuple[int, int], set[str]]] = {}
    if cache is not None and cache.exists():
        known = pickle.loads(cache.read_bytes())  # noqa: S301 - this function wrote it
    current = {}
    for name, path in modules.items():
        status = path.stat()
        stamp = (status.st_mtime_ns, status.st_size)
        entry = known.get(name)
        current[name] = entry if entry and entry[0] == stamp else (stamp, _import_targets(name, path))
    if cache is not None and current != known:
        cache.write_bytes(pickle.dumps(current))
    return {name: targets for name, (_, targets) in current.items()}


def subprocess_tests(changed: Iterable[str], root: Path) -> set[str]:
    """Generated code runs outside the process observed by the test map and import graph."""
    scaffold = "tests/component/test_extension_scaffold.py"
    if (root / scaffold).is_file() and any(
        path in {"pyproject.toml", "agentflow_core/cli.py", "agentflow_core/ui_icon_contract.py"}
        or path.startswith(
            ("agentflow_core/extensions/", "agentflow_core/content_sources/", "agentflow_core/decorators/")
        )
        for path in changed
    ):
        return {scaffold}
    return set()


def related_tests(
    changed: list[str], root: Path = ROOT, cache: Path | None = None, imports: dict[str, set[str]] | None = None
) -> list[str]:
    """``imports``: what each module imports, when the caller already knows; see ``with_parents``."""
    modules = _modules(root)
    known = set(modules)
    by_path = {path.relative_to(root).as_posix(): name for name, path in modules.items()}
    importers: dict[str, set[str]] = defaultdict(set)
    imports = imports or _all_import_targets(modules, cache)
    for name in known:
        for target in (imports.get(name, set()) & known) - {name}:
            importers[target].add(name)

    def importers_of(start: set[str]) -> set[str]:
        """``start`` plus every module that imports one of them, directly or transitively."""
        reached = set(start)
        queue = deque(start)
        while queue:
            for importer in importers[queue.popleft()]:
                if importer not in reached:
                    reached.add(importer)
                    queue.append(importer)
        return reached

    def paths(names: set[str]) -> set[str]:
        return {modules[name].relative_to(root).as_posix() for name in names}

    changed_modules = {by_path[path] for path in changed if path in by_path}
    # Catalog tests read source bytes without importing the target. Include removed paths too.
    if "scripts.mutation_gate" in known and set(changed).intersection(mutation_gate.guarded_paths()):
        changed_modules.add("scripts.mutation_gate")
    affected_paths = paths(importers_of(changed_modules)) | subprocess_tests(changed, root)
    # A conftest's fixtures reach every test below it, but conftests import much of production, so following
    # production changes through them would select everything. They count only when test-side code changed.
    test_side = paths(importers_of({name for name in changed_modules if name.split(".")[0] == "tests"}))
    affected_conftest_dirs = {PurePosixPath(p).parent for p in test_side if PurePosixPath(p).name == "conftest.py"}
    selected = []
    for path in sorted(p for p in by_path if p.startswith("tests/") and PurePosixPath(p).name.startswith("test_")):
        posix = PurePosixPath(path)
        if path in affected_paths or any(directory in posix.parents for directory in affected_conftest_dirs):
            selected.append(path)
    return selected
