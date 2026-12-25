"""ORG-2/local-string-validator: a validator re-implements the shared exact-string (or trimming) check locally.

Each local copy picks its own semantics (strip or reject padding, empty allowed or not, ``type is str`` or
``isinstance``), so the same field is accepted by one module and rejected by the next. The check lives once in
``agentflow_core/utils/validation.py``; a domain validator calls it and keeps only its own error type and message.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_MAX_VALIDATOR_STATEMENTS = 5
_BANNED_NAME = "require_non_empty_str"


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = fn.args
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def _body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    body = fn.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return body


def _exits(stmts: list[ast.stmt]) -> bool:
    return all(isinstance(stmt, (ast.Return, ast.Raise)) for stmt in stmts)


def _validator_shaped(fn: ast.FunctionDef | ast.AsyncFunctionDef, *, allow_assign: bool) -> bool:
    """A handful of guard clauses and a return: the shape of a scalar validator, not of logic that uses one."""
    body = _body(fn)
    if not body or len(body) > _MAX_VALIDATOR_STATEMENTS:
        return False
    for stmt in body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            continue
        if isinstance(stmt, ast.If) and _exits(stmt.body) and _exits(stmt.orelse):
            continue
        if allow_assign and isinstance(stmt, ast.Assign):
            continue
        return False
    return True


def _strip_target(node: ast.AST) -> str | None:
    """``name`` when ``node`` is ``name.strip()``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "strip"
        and not node.args
        and not node.keywords
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    return None


def _compares_to_own_strip(fn: ast.AST, params: set[str]) -> bool:
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq))):
            continue
        left, right = node.left, node.comparators[0]
        for name, other in ((left, right), (right, left)):
            if isinstance(name, ast.Name) and name.id in params and _strip_target(other) == name.id:
                return True
    return False


def _returns_own_strip(fn: ast.AST, params: set[str]) -> bool:
    checks_str = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "isinstance"
        and len(node.args) == 2
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in params
        and isinstance(node.args[1], ast.Name)
        and node.args[1].id == "str"
        for node in ast.walk(fn)
    )
    return checks_str and any(
        isinstance(node, ast.Return) and node.value is not None and _strip_target(node.value) in params
        for node in ast.walk(fn)
    )


def check(file: SourceFile) -> Iterator[tuple[int, str]]:
    for fn in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        params = _params(fn)
        if _validator_shaped(fn, allow_assign=False) and _compares_to_own_strip(fn, params):
            yield fn.lineno, f"{fn.name}() re-implements the exact-string check"
        elif _validator_shaped(fn, allow_assign=True) and _returns_own_strip(fn, params):
            yield fn.lineno, f"{fn.name}() re-implements the trimmed-string check"
    for node in file.of(ast.Name, ast.Attribute, ast.alias):
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else node.name
        if name == _BANNED_NAME:
            yield node.lineno, f"{_BANNED_NAME} trims silently; say which contract you mean"


RULE = Rule(
    id="ORG-2/local-string-validator",
    title="local exact-string validator",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["agentflow_core/utils/validation.py"]),
    mode="block",
    fix=(
        "Use the shared family in agentflow_core/utils/validation.py: `require_exact_str(value, field)` (ValueError), "
        "`is_exact_str(value, max_length=...)` / `is_unpadded_str(value)` / `exact_str_or_none(value)` when the site "
        "raises its own error type, and `require_trimmed_str(value, field)` only where repairing padding is the "
        "contract. Keep the site's error type and message; do not re-write `value != value.strip()`."
    ),
    example="agentflow_core/goals/models.py",
    rationale=(
        "Forty-odd copies of one check drifted apart: some strip, some reject padding, some allow empty strings, so "
        "the same identity is valid in one module and invalid in the next."
    ),
)
