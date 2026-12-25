"""AST helpers shared by the TEST-2 and TEST-3 rules. Not a rule (the leading underscore keeps the loader out)."""

from __future__ import annotations

import ast
import re

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Scope, SourceFile

# Top-level packages and modules of production code (``framework``, ``app``, ``main`` ...), from PRODUCTION's globs.
PRODUCTION_ROOTS = frozenset(pattern.split("/")[0].removesuffix(".py") for pattern in PRODUCTION.include)

# Test files proper, not the helper packages under tests/.
TEST_FILES = Scope(include=("tests/**",), exclude=("**/__pycache__/**",))


def is_private_member(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _string(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def patch_target(call: ast.Call) -> tuple[str | None, ast.expr | None, str | None]:
    """A patch call's dotted string target, or its (object, attribute) pair; ``(None, None, None)`` otherwise.

    Recognises ``patch("a.b")`` / ``mock.patch`` / ``mocker.patch``, ``patch.object(obj, "attr")`` and
    ``monkeypatch.setattr`` / ``delattr`` in both their string and object forms.
    """
    func, args = call.func, call.args
    name = call_name(func)
    owner = receiver(func)
    if name == "patch" and args and (target := _string(args[0])):
        return target, None, None
    if name == "object" and owner.endswith("patch") and len(args) >= 2 and (attr := _string(args[1])):
        return None, args[0], attr
    if name in {"setattr", "delattr"} and owner.split(".")[-1] in {"monkeypatch", "mp"} and args:
        dotted = _string(args[0])
        if dotted and (name == "delattr" or len(args) == 2):
            return dotted, None, None
        if len(args) >= 2 and (attr := _string(args[1])):
            return None, args[0], attr
    return None, None, None


def production_names(file: SourceFile) -> frozenset[str]:
    """Names this test module binds by importing production code."""
    names: set[str] = set()
    for node in file.of(ast.ImportFrom):
        if (
            node.level == 0
            and node.module
            and not node.module.startswith("agentflow_core.scripts")
            and (node.module or "").split(".")[0] in PRODUCTION_ROOTS
        ):
            names.update(alias.asname or alias.name for alias in node.names)
    for node in file.of(ast.Import):
        names.update(
            (alias.asname or alias.name).split(".")[0]
            for alias in node.names
            if not alias.name.startswith("agentflow_core.scripts.") and alias.name.split(".")[0] in PRODUCTION_ROOTS
        )
    return frozenset(names)


def root_name(node: ast.expr) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


_FIXTURE_DECORATOR = re.compile(r"^(pytest\.|pytest_asyncio\.)?fixture\b")


def fixture_names(tree: ast.AST) -> set[str]:
    """Names of the pytest fixtures a parsed test module defines."""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(_FIXTURE_DECORATOR.match(ast.unparse(decorator)) for decorator in node.decorator_list)
    }
