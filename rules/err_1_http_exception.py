"""ERR-1/HTTPException: no ``HTTPException``; errors are ``ApiError`` with a registered code."""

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
    title="HTTPException raised",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Do not add HTTPException. Raise `ApiError(status_code, ErrorCode.<CODE>, message, details)` from "
        "app.api_errors with a specific code registered in agentflow_core/error_codes.py, e.g. "
        "ErrorCode.AGENT_NOT_FOUND. Extensions "
        "use `define_error_code` from agentflow_core.app.extension_api. See docs/api-errors.md."
    ),
    example="agentflow_core/app/endpoints/document_viewer.py:102",
)
