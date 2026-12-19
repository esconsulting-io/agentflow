"""List the test modules related to the files changed against a base ref (``make test-changed``).

A test module is related when it changed, when it imports a changed first-party module directly or through other
first-party modules, or when a ``conftest.py`` above it changed or imports changed test-side code (``tests/``).
The import graph is static and counts every import, including ones inside functions, so it over-selects rather than
misses. Changes outside Python source (SQL, YAML content, ``pyproject.toml``) map to no test; the full suites still
cover them in CI.

Module discovery follows ``scripts/check_cold_imports.py``; ``tests/`` and ``scripts/`` are added because tests
import both.

    python scripts/changed_tests.py                    # against the merge base with origin/main
    python scripts/changed_tests.py --base origin/x    # against another ref
    python scripts/changed_tests.py --tier unit        # only tests/unit and tests/component (no services)
    python scripts/changed_tests.py --tier database    # everything else
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict, deque
from pathlib import Path, PurePosixPath
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import mutation_gate  # noqa: E402 - the repo root must be importable first
from scripts.check_cold_imports import first_party_modules  # noqa: E402 - the repo root must be importable first

SERVICE_FREE_ROOTS = ("tests/unit/", "tests/component/")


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


def _imports(module: str, path: Path, known: set[str]) -> set[str]:
    """First-party modules ``module`` imports anywhere in its body, with their parent packages."""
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
    reached = set()
    for target in targets:
        parts = target.split(".")
        reached.update(".".join(parts[: index + 1]) for index in range(len(parts)))
    return (reached & known) - {module}


def related_tests(changed: list[str], root: Path = ROOT) -> list[str]:
    modules = _modules(root)
    known = set(modules)
    by_path = {path.relative_to(root).as_posix(): name for name, path in modules.items()}
    importers: dict[str, set[str]] = defaultdict(set)
    for name, path in modules.items():
        for target in _imports(name, path, known):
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
    affected_paths = paths(importers_of(changed_modules))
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="origin/main", help="ref to diff against (merge base); default origin/main")
    parser.add_argument(
        "--tier",
        choices=("all", "unit", "database"),
        default="all",
        help="unit: only tests/unit and tests/component; database: every other test",
    )
    args = parser.parse_args(argv)
    tests = related_tests(changed_files(args.base))
    if args.tier != "all":
        tests = [path for path in tests if path.startswith(SERVICE_FREE_ROOTS) == (args.tier == "unit")]
    print("\n".join(tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
