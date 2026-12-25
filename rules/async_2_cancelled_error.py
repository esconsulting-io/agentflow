"""ASYNC-2/cancelled-with-others: cancellation caught together with ordinary errors and not re-raised.

Rulebook: ASYNC-2. Fixtures: rules/fixtures/async_2_cancelled_error/.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_CANCEL = frozenset({"CancelledError"})
_EVERYTHING = frozenset({"BaseException"})


def _caught_names(handler: ast.ExceptHandler) -> list[str]:
    node = handler.type
    elements = node.elts if isinstance(node, ast.Tuple) else [node] if node is not None else []
    names = []
    for element in elements:
        if isinstance(element, ast.Attribute):
            names.append(element.attr)
        elif isinstance(element, ast.Name):
            names.append(element.id)
        else:
            names.append(ast.unparse(element))
    return names


def _mixes_cancellation(handler: ast.ExceptHandler) -> str | None:
    """Why the handler catches cancellation together with ordinary errors, or None."""
    if handler.type is None:
        return "bare except"
    names = _caught_names(handler)
    if _EVERYTHING & set(names):
        return "except BaseException"
    if _CANCEL & set(names) and len(names) > 1:
        return f"except ({', '.join(names)})"
    return None


def _walk_body(nodes: list[ast.stmt]) -> Iterator[ast.AST]:
    """Every node in the handler body, not descending into nested functions, lambdas or classes."""
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                stack.append(child)


def _reraises(handler: ast.ExceptHandler) -> bool:
    """A bare ``raise`` or ``raise <bound name>`` anywhere in the handler re-raises the cancellation."""
    for node in _walk_body(handler.body):
        if not isinstance(node, ast.Raise):
            continue
        if node.exc is None:
            return True
        if handler.name and isinstance(node.exc, ast.Name) and node.exc.id == handler.name and node.cause is None:
            return True
    return False


_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical", "log"})


def _forwards(handler: ast.ExceptHandler) -> bool:
    """The handler hands the bound exception on (stores it, queues it, collects it) for a later re-raise.

    ``input_error = exc``, ``await queue.put(exc)``, ``failures.append((i, exc))``. Logging it is not forwarding.
    """
    name = handler.name
    if not name:
        return False

    def uses(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))

    for node in _walk_body(handler.body):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and uses(node.value):
            return True
        if isinstance(node, ast.Call) and any(uses(arg) for arg in node.args):
            func = node.func
            callee = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if callee not in _LOG_METHODS and callee not in {"str", "repr", "type", "print"}:
                return True
    return False


def _handlers(node: ast.AST, unwinding: bool = False) -> Iterator[tuple[ast.ExceptHandler, bool]]:
    """Every except handler, with whether it sits inside an enclosing handler of the same function that re-raises.

    A cleanup ``try`` inside such a handler may swallow a second cancellation: the enclosing ``raise`` still
    propagates the original exception, and the task stays marked as cancelling.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            yield from _handlers(child, False)
        elif isinstance(child, ast.ExceptHandler):
            yield child, unwinding
            yield from _handlers(child, unwinding or _reraises(child))
        else:
            yield from _handlers(child, unwinding)


def check(file: SourceFile):
    for handler, unwinding in _handlers(file.tree):
        why = _mixes_cancellation(handler)
        if why and not unwinding and not _reraises(handler) and not _forwards(handler):
            yield handler.lineno, f"{why} swallows cancellation"


RULE = Rule(
    id="ASYNC-2/cancelled-with-others",
    title="cancellation caught with ordinary errors and not re-raised",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION,
    waiver_cases={
        "process-boundary": (
            "the outermost loop of a process or supervised worker, where cancellation means shutdown and the handler "
            "logs and returns"
        ),
    },
    fix=(
        "Catch `asyncio.CancelledError` in its own `except` clause and end it with `raise` (run cleanup that must "
        "finish through `await_cancellation_safe(...)` from agentflow_core.utils.async_tasks first). Catch ordinary "
        "errors in a separate clause. A `raise OtherError(...) from e` does not count as re-raising."
    ),
    example="agentflow_core/utils/async_tasks.py:21",
    rationale=(
        "Swallowing CancelledError turns a user's Stop or a client disconnect into a silent no-op: the request keeps "
        "running and the task can never be cancelled."
    ),
)
