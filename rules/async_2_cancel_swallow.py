"""ASYNC-2/cancel-swallow: an async function catches ``CancelledError`` alone and carries on as if nothing happened.

Handlers that catch cancellation together with ordinary errors (a tuple, ``BaseException`` or a bare ``except``) belong
to ASYNC-2/cancelled-with-others; this rule covers the clause that names only ``CancelledError``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules._ast import call_name, is_log_call
from rules.engine.api import Rule, SourceFile, Visitor

_LOG_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _catches_only_cancellation(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {call_name(name) for name in names} == {"CancelledError"}


def _walk_body(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node of ``body`` except the insides of nested functions and classes (they run later, elsewhere)."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _reraises(handler: ast.ExceptHandler) -> bool:
    return any(isinstance(node, ast.Raise) for node in _walk_body(handler.body))


def _hands_on(handler: ast.ExceptHandler) -> bool:
    """``except CancelledError as exc: error = exc`` / ``queue.put(exc)``: the exception is carried to an owner that
    re-raises it (across a task or generator boundary, or after cleanup). Logging it does not count."""
    if handler.name is None:
        return False
    log_args: set[int] = set()
    for node in _walk_body(handler.body):
        if isinstance(node, ast.Call) and is_log_call(node.func, _LOG_LEVELS):
            log_args.update(id(sub) for sub in ast.walk(node))
    return any(
        isinstance(node, ast.Name)
        and node.id == handler.name
        and isinstance(node.ctx, ast.Load)
        and id(node) not in log_args
        for node in _walk_body(handler.body)
    )


def check(file: SourceFile):
    def visit(node: ast.AST, in_async: bool, reraising_outer: bool) -> Iterator[tuple[int, str]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from visit(child, isinstance(child, ast.AsyncFunctionDef), False)
                continue
            if isinstance(child, ast.Lambda | ast.ClassDef):
                yield from visit(child, False, False)
                continue
            outer = reraising_outer
            if isinstance(child, ast.ExceptHandler):
                reraises = _reraises(child)
                if (
                    in_async
                    and _catches_only_cancellation(child)
                    and not reraises
                    and not outer
                    and not _hands_on(child)
                ):
                    yield child.lineno, "except CancelledError without re-raise"
                outer = outer or reraises
            yield from visit(child, in_async, outer)

    yield from visit(file.tree, False, False)


RULE = Rule(
    id="ASYNC-2/cancel-swallow",
    title="CancelledError caught on its own and not re-raised",
    detector=Visitor(check),
    mode="block",
    waiver_cases={
        "process-boundary": (
            "the last step of a detached shutdown-drained task, where cancellation means shutdown and the handler "
            "records what it has and returns"
        ),
    },
    fix=(
        "Let cancellation propagate: catch `asyncio.CancelledError` in its own clause, do the cleanup, then `raise`. "
        "A write that must finish even when cancelled goes through `await_cancellation_safe(...)`; owned child tasks "
        "are stopped with `cancel_and_drain(...)` (agentflow_core.utils.async_tasks). To "
        "carry the exception across a task "
        "or generator boundary, bind it (`as exc`) and hand it to the owner that re-raises it."
    ),
    example="agentflow_core/agents/agent.py:4831",
    rationale=(
        "A swallowed CancelledError turns a user stop, a client disconnect or a shutdown into a silent no-op: the task "
        "keeps running, TaskGroup and timeout() lose track of it, and the caller never learns it was cancelled."
    ),
)
