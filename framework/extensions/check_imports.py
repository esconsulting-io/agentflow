"""Default-deny check that an extension package imports AgentFlow Core only through the public extension API.

Run it from the extension repository root against the extension's own packages::

    python -m framework.extensions.check_imports my_extension [content ...] [--exceptions core-import-boundary.json]

An import of a Core package is allowed when it names a public root (``framework.extensions``,
``framework.extensions.api.<capability>``, ``app.extension_api``, ``app.extension_artifacts``) and, for
``from <root> import <name>``, when ``<name>`` is in that root's ``__all__`` or is a public capability module. Every
other Core import, including ``importlib.import_module("<core module>")``, fails unless the exceptions file records it.

The exceptions file is the reviewed list of private host dependencies a trusted installation keeps (rulebook LAYER-3,
docs/extension-api-v1.md "Curated authoring versus advanced host integration")::

    {
      "version": 1,
      "reasons": {"<reason id>": "<why this kind of dependency stays private>"},
      "exceptions": [
        {"path": "<file relative to --root>", "module": "<core module>", "symbols": ["<name>"], "reason": "<reason id>"}
      ]
    }

A whole-module import (``import x`` or ``import_module("x")``) is recorded with the symbol ``__module__``. Names
inside a public root are never exception-eligible: export them or stop using them. Exceptions that no longer match an
import fail as stale, so the file only shrinks. Files under ``migrations/`` or ``alembic/`` directories are skipped:
historical migrations keep the imports they were written with.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import importlib
import json
from pathlib import Path
import pkgutil
import sys

PUBLIC_ROOTS = ("framework.extensions", "app.extension_api", "app.extension_artifacts")
# Top-level packages and modules AgentFlow Core installs (pyproject [tool.setuptools]).
CORE_PACKAGES = frozenset(
    {
        "agents",
        "app",
        "artifacts",
        "config",
        "connection_providers",
        "content_packs",
        "eval_datasets",
        "eval_environments",
        "framework",
        "knowledge_bases",
        "main",
        "migrations",
        "prompts",
        "sandbox",
        "scripts",
        "skills",
        "tools",
    }
)
MODULE_SYMBOL = "__module__"
_SKIPPED_DIRS = frozenset({"migrations", "alembic", "__pycache__", ".venv", "node_modules", ".git"})


def public_modules() -> list[str]:
    """Every public extension root: the fixed roots plus each ``framework.extensions.api`` capability module."""
    api = importlib.import_module("framework.extensions.api")
    capability = sorted(f"framework.extensions.api.{info.name}" for info in pkgutil.iter_modules(api.__path__))
    return [*PUBLIC_ROOTS, *capability]


@dataclass(frozen=True, order=True)
class CoreImport:
    path: str
    line: int
    module: str
    symbol: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.path, self.module, self.symbol)


def _is_core(module: str, own_packages: frozenset[str]) -> bool:
    top = module.split(".")[0]
    return top in CORE_PACKAGES and top not in own_packages


def _import_module_target(node: ast.Call) -> str | None:
    func = node.func
    named = (isinstance(func, ast.Attribute) and func.attr == "import_module") or (
        isinstance(func, ast.Name) and func.id in {"import_module", "__import__"}
    )
    if named and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return node.args[0].value
    return None


def private_core_imports(
    source: str,
    path: str,
    *,
    exports: dict[str, frozenset[str]],
    own_packages: frozenset[str] = frozenset(),
) -> list[CoreImport]:
    """Every import in ``source`` of Core that does not go through a public root's exports."""
    found = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            if not _is_core(node.module, own_packages):
                continue
            for alias in node.names:
                public = alias.name in exports.get(node.module, ()) or f"{node.module}.{alias.name}" in exports
                if not public:
                    found.append(CoreImport(path, node.lineno, node.module, alias.name))
        elif isinstance(node, ast.Import):
            found.extend(
                CoreImport(path, node.lineno, alias.name, MODULE_SYMBOL)
                for alias in node.names
                if _is_core(alias.name, own_packages) and alias.name not in exports
            )
        elif isinstance(node, ast.Call):
            module = _import_module_target(node)
            if module and _is_core(module, own_packages) and module not in exports:
                found.append(CoreImport(path, node.lineno, module, MODULE_SYMBOL))
    return found


def _python_files(target: Path) -> Iterator[Path]:
    if target.is_file():
        yield target
        return
    for path in sorted(target.rglob("*.py")):
        if not _SKIPPED_DIRS.intersection(path.relative_to(target).parts):
            yield path


def _own_packages(targets: Iterable[Path]) -> frozenset[str]:
    """Top-level names the scanned code itself defines, so its own imports are not mistaken for Core."""
    names = set()
    for target in targets:
        if target.is_dir() and (target / "__init__.py").is_file():
            names.add(target.name)
        elif target.is_dir():
            names.update(child.name for child in target.iterdir() if (child / "__init__.py").is_file())
    return frozenset(names)


def load_exceptions(path: Path, public: Iterable[str]) -> tuple[set[tuple[str, str, str]], list[str]]:
    """The allowed (path, module, symbol) triples, and every problem with the file itself."""
    policy = json.loads(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    if policy.get("version") != 1:
        problems.append(f"{path}: version must be 1, found {policy.get('version')!r}")
    reasons = policy.get("reasons", {})
    public_set = set(public)
    allowed: set[tuple[str, str, str]] = set()
    for entry in policy.get("exceptions", []):
        where = f"{path}: exception {entry.get('path')} {entry.get('module')}"
        if entry.get("module") in public_set:
            problems.append(f"{where}: names inside a public root are not exception-eligible; export them instead")
        if entry.get("reason") not in reasons:
            problems.append(f"{where}: reason {entry.get('reason')!r} is not declared under 'reasons'")
        symbols = entry.get("symbols") or []
        if not symbols:
            problems.append(f"{where}: lists no symbols")
        for symbol in symbols:
            identity = (entry["path"], entry["module"], symbol)
            if identity in allowed:
                problems.append(f"{where}: duplicate symbol {symbol!r}")
            allowed.add(identity)
    return allowed, problems


def check(targets: list[Path], root: Path, exceptions: Path | None) -> list[str]:
    """Every failure line for ``targets``; empty when the packages use only the public API and recorded exceptions."""
    public = public_modules()
    exports: dict[str, frozenset[str]] = {
        name: frozenset(getattr(importlib.import_module(name), "__all__", ())) for name in public
    }
    own = _own_packages(targets)
    found: list[CoreImport] = []
    for target in targets:
        for file in _python_files(target):
            rel = file.resolve().relative_to(root.resolve()).as_posix()
            found.extend(private_core_imports(file.read_text(encoding="utf-8"), rel, exports=exports, own_packages=own))
    allowed, problems = load_exceptions(exceptions, public) if exceptions else (set(), [])
    failures = list(problems)
    failures.extend(
        f"{item.path}:{item.line} LAYER-3/core-import {item.module}.{item.symbol} is not on the public extension API. "
        "Import it from a public root, or record a reviewed private dependency in the exceptions file."
        for item in sorted(found)
        if item.key not in allowed
    )
    scanned = {item.key for item in found}
    failures.extend(
        f"{exceptions}: stale exception {path}: {module}.{symbol}; remove it"
        for path, module, symbol in sorted(allowed - scanned)
    )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m framework.extensions.check_imports",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="+", type=Path, help="extension packages, directories or files to check")
    parser.add_argument("--exceptions", type=Path, help="reviewed private Core dependencies (JSON, version 1)")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="base for exception paths (default: cwd)")
    args = parser.parse_args(argv)
    failures = check(args.paths, args.root, args.exceptions)
    for line in failures:
        sys.stdout.write(line + "\n")
    if not failures:
        sys.stdout.write(f"Core imports: {', '.join(map(str, args.paths))} use only the public extension API.\n")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
