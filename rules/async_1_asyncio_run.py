"""ASYNC-1/asyncio-run: library code never starts its own event loop."""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def _is_main_guard(node: ast.AST) -> bool:
    """``if __name__ == "__main__":``"""
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    sides = [node.test.left, *node.test.comparators]
    return any(isinstance(s, ast.Name) and s.id == "__name__" for s in sides) and any(
        isinstance(s, ast.Constant) and s.value == "__main__" for s in sides
    )


def _no_running_loop_handler(try_node: ast.Try, handler: ast.ExceptHandler) -> bool:
    """``try: asyncio.get_running_loop() except RuntimeError: ...``: the handler runs only when no loop is running."""
    caught = handler.type
    if caught is None or call_name(caught) != "RuntimeError":
        return False
    return any(
        isinstance(node, ast.Call) and call_name(node.func) == "get_running_loop"
        for stmt in try_node.body
        for node in ast.walk(stmt)
    )


def check(file: SourceFile):
    def visit(node: ast.AST, allowed: bool) -> Iterator[tuple[int, str]]:
        if isinstance(node, ast.Try):
            for child in (*node.body, *node.orelse, *node.finalbody):
                yield from visit(child, allowed)
            for handler in node.handlers:
                yield from visit(handler, allowed or _no_running_loop_handler(node, handler))
            return
        if (
            isinstance(node, ast.Call)
            and call_name(node.func) == "run"
            and receiver(node.func) == "asyncio"
            and not allowed
        ):
            yield node.lineno, f"{ast.unparse(node.func)}(...)"
        allowed = allowed or _is_main_guard(node)
        for child in ast.iter_child_nodes(node):
            yield from visit(child, allowed)

    yield from visit(file.tree, False)


RULE = Rule(
    id="ASYNC-1/asyncio-run",
    title="asyncio.run outside a process entrypoint",
    detector=Visitor(check),
    scope=PRODUCTION.but(
        exclude=[
            "agentflow_core/database/tenant_provisioning*",
            "agentflow_core/workers/tenant_provisioning_worker.py",
            "agentflow_core/knowledge/parser_worker.py",
        ]
    ),
    fix=(
        "Library code is called from a running loop: make the function async and await it; a worker thread hands "
        "work back with `asyncio.run_coroutine_threadsafe(coro, app_loop)`. Only process entrypoints start a loop: an "
        '`if __name__ == "__main__":` block, the tenant provisioning and parser child processes (excluded above), or '
        "a sync teardown that first checked `asyncio.get_running_loop()` raised RuntimeError (no loop is running)."
    ),
    example="agentflow_core/tools/sandbox/host_bridge.py",
    rationale=(
        "A second event loop in a worker thread blocks that thread for the whole coroutine and cannot use any "
        "loop-bound resource (DB pools, Redis, httpx clients) of the application loop."
    ),
)
