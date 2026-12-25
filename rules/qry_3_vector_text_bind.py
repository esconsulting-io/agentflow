"""QRY-3/vector-text-bind: an embedding bound as pgvector text (``'[0.1, ...]'``) instead of a ``float4[]``."""

from __future__ import annotations

import ast
import itertools
import re

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# A bind placeholder cast straight to vector: the driver must send the vector as text.
_TEXT_VECTOR_BIND = re.compile(
    r"(?:\$\d+|(?<![:\w]):\w+)\s*::\s*vector\b|CAST\(\s*(?:\$\d+|(?<![:\w]):\w+)\s+AS\s+vector\s*\)",
    re.IGNORECASE,
)
_FSTRING_VECTOR_CAST = re.compile(r"^\s*::\s*vector\b|^\s+AS\s+vector\s*\)", re.IGNORECASE)


def _is_float_join(node: ast.expr) -> bool:
    """``", ".join(str(float(x)) for x in vector)``: a hand-written vector text encoder."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and any(
            isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and inner.func.id == "float"
            for arg in node.args
            for inner in ast.walk(arg)
        )
    )


def check(file: SourceFile):
    for node in file.of(ast.Constant):
        if isinstance(node.value, str):
            for match in _TEXT_VECTOR_BIND.finditer(node.value):
                yield node.lineno + node.value[: match.start()].count("\n"), f"{match.group(0)!r}"
    for joined in file.of(ast.JoinedStr):
        for previous, part in itertools.pairwise(joined.values):
            if (
                isinstance(previous, ast.FormattedValue)
                and isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and _FSTRING_VECTOR_CAST.match(part.value)
            ):
                yield joined.lineno, f"{{{ast.unparse(previous.value)}}}{part.value.split()[0]}"
    for binop in file.of(ast.BinOp):
        if isinstance(binop.op, ast.Add) and (_is_float_join(binop.left) or _is_float_join(binop.right)):
            yield binop.lineno, "vector rendered as a text literal"


RULE = Rule(
    id="QRY-3/vector-text-bind",
    title="embedding bound as pgvector text",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Bind the vector as a Python list of floats and cast through float4[]: `$1::float4[]::vector` (asyncpg) or "
        "`CAST(CAST(:embedding AS real[]) AS vector)` (SQLAlchemy text). Never format `'[0.1, 0.2, ...]'` yourself."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py:288",
    rationale=(
        "A text literal turns every float into ~20 characters that Python formats and Postgres parses: a "
        "2000-dimension chunk costs ~40 KB of text per vector column instead of 8 KB of binary float4, on every row "
        "of a KB build."
    ),
)
