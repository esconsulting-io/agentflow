"""ERR-5: broad ``except`` handlers must not turn outages into 4xx, and must re-raise or log the traceback."""

from __future__ import annotations

import ast

from rules._ast import call_name, is_broad_handler
from rules.engine.api import Rule, SourceFile, Visitor

_STATUS_ERRORS = frozenset({"HTTPException", "ApiError"})


def _client_error_status(call: ast.Call) -> bool:
    """``HTTPException(403, ...)``, ``ApiError(status_code=401, ...)``, ``status.HTTP_404_NOT_FOUND``: a 4xx."""
    status = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "status_code"), None)
    if isinstance(status, ast.Constant) and isinstance(status.value, int):
        return 400 <= status.value < 500
    return isinstance(status, ast.Attribute) and status.attr.startswith("HTTP_4")


def _broad_handlers(file: SourceFile):
    for handler in file.of(ast.ExceptHandler):
        if is_broad_handler(handler):
            nodes = [node for statement in handler.body for node in ast.walk(statement)]
            yield handler, nodes, [node for node in nodes if isinstance(node, ast.Raise)]


def check_4xx(file: SourceFile):
    for _handler, _nodes, raises in _broad_handlers(file):
        for node in raises:
            if (
                isinstance(node.exc, ast.Call)
                and call_name(node.exc.func) in _STATUS_ERRORS
                and _client_error_status(node.exc)
            ):
                yield node.lineno, f"{ast.unparse(node.exc.func)}(4xx) from a broad except"


def check_traceback(file: SourceFile):
    for handler, nodes, raises in _broad_handlers(file):
        traceback_logged = any(
            isinstance(node, ast.Call)
            and (
                call_name(node.func) == "exception"
                or any(
                    k.arg == "exc_info" and not (isinstance(k.value, ast.Constant) and not k.value.value)
                    for k in node.keywords
                )
            )
            for node in nodes
        )
        if not raises and not traceback_logged:
            yield handler.lineno, "no raise, no traceback"


RULES = [
    Rule(
        id="ERR-5/broad-catch-4xx",
        title="broad except turns any failure into a 4xx",
        mode="block",
        detector=Visitor(check_4xx),
        fix=(
            "Catch the specific exceptions that mean the client is wrong and map only those to 4xx. An outage or bug "
            "behind a broad catch is a 503 (or re-raised), never 401/403/404: a 401 makes clients re-authenticate in "
            "a loop."
        ),
        example="agentflow_core/app/middleware/auth/routing.py:125",
        fixtures="err_5_broad_catch_4xx",
    ),
    Rule(
        id="ERR-5/broad-catch-no-traceback",
        title="broad except that neither re-raises nor logs a traceback",
        mode="block",
        detector=Visitor(check_traceback),
        fix=(
            "A broad handler re-raises (`raise ... from exc`) or logs with the traceback: `logger.exception(...)` or "
            "`exc_info=True`. Keep the `# noqa: BLE001  — <reason>` on the except line."
        ),
        example="agentflow_core/observability/metrics.py:78",
        fixtures="err_5_broad_catch_no_traceback",
        waiver_cases={
            "sensitive-message": (
                "the exception text may carry user or secret data that must stay out of logs (a test asserts it); "
                "the handler logs the exception type and the failure event without the traceback"
            ),
            "sandbox-envelope": (
                "a resource-limited worker process that loads no framework logging and reports every failure to its "
                "parent as a fixed error envelope"
            ),
        },
    ),
]
