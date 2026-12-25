"""ASYNC-2/suppressed-cancellation: streaming cleanup that awaits under ``suppress(CancelledError/BaseException)``."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import Rule, Scope, SourceFile, Visitor

_CANCELLATION = frozenset({"CancelledError", "BaseException"})


def _suppresses_cancellation(item: ast.withitem) -> bool:
    expr = item.context_expr
    return (
        isinstance(expr, ast.Call)
        and call_name(expr.func) == "suppress"
        and any(call_name(arg) in _CANCELLATION for arg in expr.args)
    )


def check(file: SourceFile):
    for node in file.of(ast.With, ast.AsyncWith):
        if any(_suppresses_cancellation(item) for item in node.items) and any(
            isinstance(child, ast.Await) for statement in node.body for child in ast.walk(statement)
        ):
            yield node.lineno, "await under suppress(CancelledError/BaseException)"


RULE = Rule(
    id="ASYNC-2/suppressed-cancellation",
    title="streaming cleanup swallows cancellation",
    detector=Visitor(check),
    scope=Scope(include=("agentflow_core/streaming/**",)),
    mode="block",
    fix=(
        "Drain owned tasks with `await cancel_and_drain([task])` and run durable cleanup through "
        "`await_cancellation_safe(...)` (agentflow_core.utils.async_tasks); SSE disconnect cleanup goes through "
        "`_shielded_bounded_cleanup` in agentflow_core/streaming/response.py."
    ),
    example="agentflow_core/streaming/response.py",
    rationale=(
        "A disconnect cancels the response task; `suppress(BaseException)` around the await hides that cancellation "
        "and an unshielded await is itself cancelled, so cleanup can be skipped or the request task left unwound."
    ),
)
