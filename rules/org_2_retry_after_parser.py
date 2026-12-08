"""ORG-2/retry-after-parser: a Retry-After header is read by the one shared parser, not by a local copy."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_HEADER = "retry-after"
_PARSER = "parse_retry_after"
_OWNER = "framework/utils/http_headers.py"


def _is_header_key(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lower() == _HEADER


def _header_reads(file: SourceFile):
    """``headers.get("Retry-After", ...)`` and ``headers["Retry-After"]`` reads (membership tests are not reads)."""
    for node in file.of(ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and call_name(func) == "get" and node.args and _is_header_key(node.args[0]):
            yield node
    for node in file.of(ast.Subscript):
        if isinstance(node.ctx, ast.Load) and _is_header_key(node.slice):
            yield node


def check(file: SourceFile):
    handed_to_parser = {
        id(arg)
        for call in file.of(ast.Call)
        if call_name(call.func) == _PARSER
        for arg in [*call.args, *(keyword.value for keyword in call.keywords)]
    }
    for node in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        if node.name.lstrip("_") == _PARSER:
            yield node.lineno, f"def {node.name}: a second Retry-After parser"
    for read in _header_reads(file):
        if id(read) not in handed_to_parser:
            yield read.lineno, f"{ast.unparse(read)} parsed locally"


RULE = Rule(
    id="ORG-2/retry-after-parser",
    title="Retry-After header parsed outside the shared parser",
    detector=Visitor(check),
    # app/asgi.py copies the Retry-After of the app's own HTTPException (always str(int) it wrote) into the error
    # envelope; it is not reading a peer's header.
    scope=PRODUCTION.but(exclude=["app/asgi.py", _OWNER]),
    fix=(
        "Pass the header value straight to framework.utils.http_headers.parse_retry_after(...), which handles "
        "delay-seconds and HTTP-dates (RFC 9110 section 10.2.3) and returns None for anything else; apply your own "
        "default or bound to its result."
    ),
    example="framework/connections/runtime.py:271",
    rationale=(
        "Local parsers drifted: one accepted negative and exponent values, one rejected fractions, one ignored "
        "HTTP-dates. One parser gives every client the same wait for the same header."
    ),
)
