"""ERR-1/HTTPException: no new ``HTTPException``; errors are ``ApiError`` with a registered code."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) == "HTTPException":
            yield node.lineno, "HTTPException(...)"


RULE = Rule(
    id="ERR-1/HTTPException",
    title="new HTTPException",
    mode="ratchet",
    detector=Visitor(check),
    fix=(
        "Do not add HTTPException. Raise `ApiError(status_code, code, message, details)` from app.api_errors. "
        "Existing sites are being converted (ERR-1 campaign); the count only shrinks."
    ),
    example="app/api_errors.py:58",
)
