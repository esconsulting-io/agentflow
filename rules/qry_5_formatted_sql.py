"""QRY-5/formatted-sql: formatted SQL handed to an execution call, in the shapes ruff S608 misses.

S608 is a keyword match over the text of each string-building expression (``SELECT .. FROM``, ``DELETE FROM``,
``INSERT .. VALUES``, ``UPDATE .. SET``), wherever the string ends up. It misses SQL without those keyword pairs:
DDL and ``SET`` statements, ``SELECT fn(...)`` with no ``FROM``, ``INSERT .. SELECT``, and fragments (``WHERE ..``,
``AND {col} = ..``) that are formatted into a variable and executed later.

This rule looks from the other end: the argument of ``text(...)`` / ``sa.text(...)`` / ``sqlalchemy.text(...)``,
``exec_driver_sql(...)``, ``execute(...)`` and asyncpg's ``fetch`` / ``fetchrow`` / ``fetchval`` / ``executemany``.
When that argument is built by interpolation (an f-string with a ``{value}``, ``%`` formatting, ``.format(...)`` or
``+`` concatenation with a non-literal operand), directly or through a variable assigned in the same function or at
module level, the call is reported, unless the building expression already matches S608 (S608 owns that site).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import io
import re
import tokenize

from rules.engine.api import Rule, SourceFile, Visitor
from rules.qry_5_s608 import SAFE_SQL_CASES

_TEXT_CALLS = frozenset({"text"})
_EXECUTE_CALLS = frozenset({"execute", "exec_driver_sql", "fetch", "fetchrow", "fetchval", "executemany"})
# ruff's S608 pattern (flake8-bandit hardcoded-sql-expression), applied to the source text of the literal parts.
_S608 = re.compile(r"(?is)\b(?:select\s.+\sfrom\s|delete\s+from\s|(?:insert|replace)\s.+\svalues\s|update\s.+\sset\s)")


def _is_str_literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _has_interpolation(node: ast.JoinedStr) -> bool:
    return any(isinstance(value, ast.FormattedValue) for value in node.values)


def _concat_leaves(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _concat_leaves(node.left) + _concat_leaves(node.right)
    return [node]


def _is_built(node: ast.expr) -> bool:
    """A string built from runtime parts: f-string with a ``{value}``, ``%`` / ``.format`` on a literal, or ``+``."""
    if isinstance(node, ast.JoinedStr):
        return _has_interpolation(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _is_str_literal(node.left) or isinstance(node.left, ast.JoinedStr)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _is_str_literal(node.func.value) and bool(node.args or node.keywords)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        leaves = _concat_leaves(node)
        literal = any(_is_str_literal(leaf) or isinstance(leaf, ast.JoinedStr) for leaf in leaves)
        dynamic = any(
            not _is_str_literal(leaf) and not (isinstance(leaf, ast.JoinedStr) and not _has_interpolation(leaf))
            for leaf in leaves
        )
        return literal and dynamic
    return False


def _owned_by_s608(file: SourceFile, node: ast.expr) -> bool:
    """Whether ruff S608 reports this building expression itself (its literal parts match the S608 pattern)."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [leaf for leaf in _concat_leaves(node) if _is_str_literal(leaf) or isinstance(leaf, ast.JoinedStr)]
    elif isinstance(node, ast.BinOp):
        parts = [node.left]
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        parts = [node.func.value]
    else:
        parts = [node]
    text = "".join(_literal_text(file, part) for part in parts)
    return bool(_S608.search(text))


def _literal_text(file: SourceFile, node: ast.expr) -> str:
    """The raw source of a string literal's pieces, as S608 sees it: implicit concatenations joined, quotes and
    prefixes dropped; f-string ``{fields}`` and escapes such as ``\\n`` stay as written."""
    segment = ast.get_source_segment(file.source, node) or ""
    pieces: list[str] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(f"({segment})").readline))
    except (tokenize.TokenError, SyntaxError):
        return segment
    for token in tokens:
        if token.type == tokenize.STRING:
            match = _STRING_TOKEN.match(token.string)
            if match is None:
                continue
            pieces.append(match.group("body"))
        elif token.type == getattr(tokenize, "FSTRING_MIDDLE", -1):  # Python 3.12+: literal parts only
            pieces.append(token.string)
    return "".join(pieces)


_STRING_TOKEN = re.compile(r"(?s)^[rRbBuUfF]*(?P<quote>'''|\"\"\"|'|\")(?P<body>.*)(?P=quote)$")


def _enclosing_scopes(file: SourceFile) -> dict[int, ast.AST]:
    """``id(call)`` -> the innermost function (or the module) that contains it."""
    owner: dict[int, ast.AST] = {}
    stack: list[tuple[ast.AST, ast.AST]] = [(file.tree, file.tree)]
    while stack:
        node, scope = stack.pop()
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else scope
            if isinstance(child, ast.Call):
                owner[id(child)] = inner
            stack.append((child, inner))
    return owner


def _assigned_values(scope: ast.AST, name: str) -> Iterator[ast.expr]:
    """Values assigned to ``name`` in ``scope``'s own body (``=``, annotated ``=`` and ``+=``)."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            yield node.value
        elif (
            isinstance(node, (ast.AnnAssign, ast.AugAssign))
            and node.value is not None
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
                yield ast.BinOp(left=node.target, op=ast.Add(), right=node.value)
            elif isinstance(node, ast.AnnAssign):
                yield node.value
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _is_sink(call: ast.Call) -> bool:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name in _TEXT_CALLS:
        return not isinstance(func, ast.Attribute) or ast.unparse(func.value) in ("sa", "sqlalchemy")
    return name in _EXECUTE_CALLS and isinstance(func, ast.Attribute)


def formatted_sql(file: SourceFile):
    scopes = _enclosing_scopes(file)
    for call in file.of(ast.Call):
        if not call.args or not _is_sink(call):
            continue
        argument = call.args[0]
        if _is_built(argument):
            candidates = [argument]
            via = ""
        elif isinstance(argument, ast.Name):
            scope = scopes.get(id(call), file.tree)
            candidates = [value for value in _assigned_values(scope, argument.id) if _is_built(value)]
            if not candidates and scope is not file.tree:
                candidates = [value for value in _assigned_values(file.tree, argument.id) if _is_built(value)]
            via = f" via `{argument.id}`"
        else:
            continue
        unowned = [node for node in candidates if not _owned_by_s608(file, node)]
        if unowned:
            yield call.lineno, f"SQL formatted from runtime parts{via} reaches an execution call"


RULE = Rule(
    id="QRY-5/formatted-sql",
    title="formatted SQL reaches text()/execute() (shapes S608 misses)",
    detector=Visitor(formatted_sql),
    mode="block",
    waiver_cases=SAFE_SQL_CASES,
    fix=(
        "Bind every runtime value as a parameter (`text('... = :value')`, `$N` for asyncpg); interpolate identifiers "
        "only from a closed allowlist checked at the site. A site that is safe names its case: "
        "`# allow[QRY-5/formatted-sql:<case>]: <reason>`."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py:135",
    rationale=(
        "S608 only recognises SELECT..FROM / INSERT..VALUES / UPDATE..SET / DELETE FROM text; DDL, SET statements and "
        "fragments formatted into a variable reach the database unchecked."
    ),
)
