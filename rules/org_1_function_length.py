"""ORG-1/function-length: function bodies over 150 lines (signature, decorators and docstring excluded)."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, SourceFile, Visitor

MAX_FUNCTION_LINES = 150


def body_lines(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Lines from the first statement after the docstring to the end of the body."""
    body = node.body
    if (
        len(body) > 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    first = body[0]
    start = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
    return (node.end_lineno or first.lineno) - start + 1


def check(file: SourceFile):
    for node in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        length = body_lines(node)
        if length > MAX_FUNCTION_LINES:
            yield node.lineno, f"{node.name}() is {length} lines"


RULE = Rule(
    id="ORG-1/function-length",
    title=f"function body longer than {MAX_FUNCTION_LINES} lines",
    mode="block",
    detector=Visitor(check),
    fix=(
        f"Extract cohesive steps into named helpers until the body is at most {MAX_FUNCTION_LINES} lines. The "
        "signature, decorators and docstring do not count."
    ),
    example="agentflow_core/tenant_discovery.py:130",
)
