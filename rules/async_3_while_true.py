"""ASYNC-3/while-true: a hand-rolled forever loop (it can die silently, stall every tenant, or never be stopped)."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, Scope, SourceFile, Visitor

# Worker code may not write ``while True`` at all: the supervision helpers own every worker loop.
_WORKER_PATHS = ("agentflow_core/app/lifespan.py", "agentflow_core/workers/")
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _exits(loop: ast.While) -> bool:
    """True when the loop body can leave the loop: a ``break`` of this loop, or a ``return``."""

    def visit(node: ast.AST, nested_loops: int) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SCOPES):
                continue
            if isinstance(child, ast.Return) or (isinstance(child, ast.Break) and nested_loops == 0):
                return True
            inner = nested_loops + isinstance(child, (ast.For, ast.AsyncFor, ast.While))
            if visit(child, inner):
                return True
        return False

    return visit(loop, 0)


def _is_generator(function: ast.AST) -> bool:
    def visit(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SCOPES):
                continue
            if isinstance(child, (ast.Yield, ast.YieldFrom)) or visit(child):
                return True
        return False

    return visit(function)


def _forever_loops(node: ast.AST, generator: bool):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _forever_loops(child, _is_generator(child))
            continue
        if isinstance(child, (ast.Lambda, ast.ClassDef)):
            yield from _forever_loops(child, False)
            continue
        if isinstance(child, ast.While) and isinstance(child.test, ast.Constant) and child.test.value is True:
            yield child, generator
        yield from _forever_loops(child, generator)


def check(file: SourceFile):
    worker = file.path.startswith(_WORKER_PATHS)
    for loop, in_generator in _forever_loops(file.tree, False):
        if worker:
            yield loop.lineno, "while True: in a worker"
        elif not in_generator and not _exits(loop):
            yield loop.lineno, "forever loop: while True with no break or return"


RULE = Rule(
    id="ASYNC-3/while-true",
    title="hand-rolled forever loop",
    detector=Visitor(check),
    scope=Scope(
        include=("agentflow_core/app/**", "agentflow_core/**"),
        exclude=(
            "agentflow_core/workers/supervision.py",
            "agentflow_core/scripts/**",
            "agentflow_core/bundled/**",
            "agentflow_core/migrations/**",
        ),
    ),
    mode="block",
    fix=(
        "Worker loops: write one bounded pass and let the framework loop it: `run_per_tenant_poller(...)` for "
        "per-tenant work or `run_periodic(...)` otherwise, started with `supervise('workers.<name>', ...)` "
        "(agentflow_core.workers.supervision; docs/supervised-workers.md). An owned task "
        "elsewhere iterates a helper from "
        "agentflow_core.utils.async_tasks instead: `async for _tick in every(seconds)`, `async for item in "
        "queue_items(queue)` or `async for _ in event_signals(event)`."
    ),
    example="agentflow_core/workers/outbox_worker.py",
    rationale=(
        "A bare loop that raises is gone for good, and one slow tenant stalls the rest; the supervisor restarts loops "
        "and gives each tenant its own timeout and backoff. Outside workers, a loop that can only end by cancellation "
        "must be an explicit owned ticker, consumer or watcher. Loops that break or return, and async generators "
        "(their consumer closes them), are fine."
    ),
)
