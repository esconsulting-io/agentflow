"""ERR-1/generic-code: an error raised without a specific registered code.

Reject ``HTTPException(...)`` and ``ApiError(...)`` whose code is one of ``TRANSITIONAL_GENERIC_CODES`` or comes from
``default_error_code(...)``. Framework fallback handlers still need the per-status codes.
"""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import Rule, SourceFile, Visitor

# The member names of agentflow_core.error_codes.TRANSITIONAL_GENERIC_CODES; a unit test keeps them in step.
GENERIC_ERROR_CODE_NAMES = frozenset(
    {
        "AUTHENTICATION_REQUIRED",
        "BAD_REQUEST",
        "CONFLICT",
        "GONE",
        "NOT_FOUND",
        "PERMISSION_DENIED",
        "RATE_LIMITED",
        "REQUEST_INVALID",
        "SERVER_ERROR",
        "SERVICE_UNAVAILABLE",
        "UNSUPPORTED_MEDIA_TYPE",
    }
)


def _code_argument(node: ast.Call) -> ast.expr | None:
    if len(node.args) > 1:
        return node.args[1]
    return next((keyword.value for keyword in node.keywords if keyword.arg == "code"), None)


def is_generic(node: ast.Call) -> bool:
    name = call_name(node.func)
    if name == "HTTPException":
        return True
    if name != "ApiError":
        return False
    code = _code_argument(node)
    if isinstance(code, ast.Attribute):
        return code.attr in GENERIC_ERROR_CODE_NAMES
    return isinstance(code, ast.Call) and call_name(code.func) == "default_error_code"


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if is_generic(node):
            yield node.lineno, f"{call_name(node.func)}(...) without a specific error code"


RULE = Rule(
    id="ERR-1/generic-code",
    title="error raised without a specific error code",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Give the raise site its own registered code (`ErrorCode.AGENT_NOT_FOUND`, not `ErrorCode.NOT_FOUND`): add a "
        "member to agentflow_core/error_codes.py with its owner and description. The per-status codes in "
        "TRANSITIONAL_GENERIC_CODES are reserved for fallback handlers. See docs/api-errors.md."
    ),
    example="agentflow_core/app/endpoints/document_viewer.py:118",
    rationale=(
        "A generic code says no more than the HTTP status, so clients branch on the message text instead. Each site "
        "gets a stable, documented code (x-error-codes in OpenAPI)."
    ),
)
