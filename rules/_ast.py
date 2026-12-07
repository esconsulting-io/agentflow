"""AST helpers shared by rule files. Not a rule (the leading underscore keeps the loader out)."""

from __future__ import annotations

import ast
from collections.abc import Iterable

ERROR_LEVELS = frozenset({"error", "exception", "critical"})
EVENT_LEVELS = ERROR_LEVELS | {"warning", "warn"}
BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})


def call_name(func: ast.expr) -> str:
    """``x.y.name(...)`` and ``name(...)`` -> ``name``."""
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def receiver(func: ast.expr) -> str:
    """``a.b.name(...)`` -> ``a.b``; a bare name has no receiver."""
    return ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""


def calls(file) -> Iterable[ast.Call]:
    return file.of(ast.Call)


def is_log_call(func: ast.expr, levels: frozenset[str]) -> bool:
    """``logger.error(...)``, ``self.logger.warning(...)``: a level method on a receiver named like a logger."""
    if not isinstance(func, ast.Attribute) or func.attr not in levels:
        return False
    owner = func.value.attr if isinstance(func.value, ast.Attribute) else getattr(func.value, "id", "")
    return owner.lower().endswith(("logger", "log")) or owner == "logging"


def is_broad_handler(handler: ast.ExceptHandler) -> bool:
    caught = handler.type
    if caught is None:
        return True
    names = caught.elts if isinstance(caught, ast.Tuple) else [caught]
    return any(call_name(name) in BROAD_EXCEPTIONS for name in names)


def imported_names(file, pairs: frozenset[tuple[str, str]]) -> frozenset[str]:
    """Local names bound by ``from module import name [as alias]`` for each (module, name) in ``pairs``."""
    return frozenset(
        alias.asname or alias.name
        for node in file.of(ast.ImportFrom)
        for alias in node.names
        if (node.module, alias.name) in pairs
    )


def docstring_nodes(tree: ast.AST) -> set[int]:
    """``id()`` of every docstring constant, so string scans can skip documentation."""
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
