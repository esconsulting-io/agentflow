"""LAYER-2/postgresql-database-methods: ``PostgreSQLDatabase`` gets no new public methods (a metric ratchet).

The rulebook (LAYER-2) puts SQL in per-aggregate store modules and freezes the public surface of the
``PostgreSQLDatabase`` god class. The measured value is the number of distinct public method names (no leading
underscore; properties count, dunders do not) that the class exposes, counting the methods it gets from its in-repo
base classes: the ``_*Mixin`` classes split out of ``postgresql.py`` are still its API, so moving a method into a
mixin does not lower the count, while moving it into a store module does. Bases are resolved through the module's
``from framework... import Name`` lines; bases outside the repo (none today) are ignored.

The key is ``<file>::PostgreSQLDatabase``. The limit is 0 (the rulebook gives no allowance), so the count may only
fall from today's value; ``make rules-update`` locks each drop in.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "LAYER-2/postgresql-database-methods"
CLASS_FILE = "agentflow_core/database/postgresql.py"
CLASS_NAME = "PostgreSQLDatabase"


def _module_file(repo: Repo, module: str) -> str | None:
    base = module.replace(".", "/")
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if (repo.root / candidate).is_file():
            return candidate
    return None


def _find_class(tree: ast.Module, name: str) -> ast.ClassDef | None:
    return next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)


def _imports(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """Local name -> (module, imported name) for ``from module import name [as alias]``."""
    return {
        alias.asname or alias.name: (node.module, alias.name)
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0
        for alias in node.names
    }


def _class_chain(repo: Repo, path: str, name: str, seen: set[tuple[str, str]]) -> Iterator[ast.ClassDef]:
    """The class and, depth first, every base class defined in this repo."""
    if (path, name) in seen:
        return
    seen.add((path, name))
    tree = repo.source(path).tree
    node = _find_class(tree, name)
    if node is None:
        return
    yield node
    imported = _imports(tree)
    for base in node.bases:
        if not isinstance(base, ast.Name):
            continue
        if _find_class(tree, base.id) is not None:
            yield from _class_chain(repo, path, base.id, seen)
        elif base.id in imported:
            module, original = imported[base.id]
            target = _module_file(repo, module)
            if target is not None:
                yield from _class_chain(repo, target, original, seen)


def public_methods(repo: Repo, path: str = CLASS_FILE, name: str = CLASS_NAME) -> set[str]:
    return {
        member.name
        for cls in _class_chain(repo, path, name, set())
        for member in cls.body
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and not member.name.startswith("_")
    }


def run(repo: Repo) -> Iterator[Finding]:
    if not (repo.root / CLASS_FILE).is_file():
        return
    node = _find_class(repo.source(CLASS_FILE).tree, CLASS_NAME)
    if node is None:
        return
    count = len(public_methods(repo))
    yield Finding(
        _ID,
        CLASS_FILE,
        node.lineno,
        f"{CLASS_NAME} exposes {count} public methods (its own and its mixins')",
        key=f"{CLASS_FILE}::{CLASS_NAME}",
        value=count,
    )


RULE = Rule(
    id=_ID,
    title="public methods on PostgreSQLDatabase",
    detector=Script(run),
    mode="block",
    metric=0,
    scope=Scope(include=("agentflow_core/database/**",)),
    fix=(
        "Do not add a public method to PostgreSQLDatabase or its `_*Mixin` bases. Put the query in the store module "
        "of its aggregate under agentflow_core/database/ (a module of functions that take an "
        "`AsyncSession`), call it from "
        "the service, and when you move an existing method out, delete it here and run `make rules-update`."
    ),
    example="agentflow_core/database/tenant_catalog.py:91",
    rationale=(
        "Every caller of every aggregate depends on one 3,700-line class, so a change to any query reloads, re-tests "
        "and risks all of them, and transaction rules hide in whichever method happens to run first."
    ),
)
