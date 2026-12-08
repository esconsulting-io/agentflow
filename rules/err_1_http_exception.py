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
        "Do not add HTTPException. Raise `ApiError(status_code, ErrorCode.<CODE>, message, details)` from "
        "app.api_errors with a code registered in framework/error_codes.py (the status's generic code, e.g. "
        "ErrorCode.NOT_FOUND, keeps the wire unchanged; ERR-1/generic-code then asks for a specific one). Extensions "
        "use `define_error_code` from app.extension_api. See docs/api-errors.md."
    ),
    example="app/endpoints/document_viewer.py:102",
)
