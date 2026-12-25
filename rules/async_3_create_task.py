"""ASYNC-3/create-task: a discarded ``create_task``/``ensure_future`` (nobody owns or awaits the task)."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, SourceFile, Visitor

_TASK_FACTORIES = frozenset({"create_task", "ensure_future"})


def _receiver_is_unowned(func: ast.Attribute) -> bool:
    receiver = func.value
    if isinstance(receiver, ast.Name):
        return receiver.id == "asyncio" or "loop" in receiver.id.lower()
    if isinstance(receiver, ast.Call):  # asyncio.get_running_loop().create_task(...)
        inner = receiver.func
        name = inner.attr if isinstance(inner, ast.Attribute) else getattr(inner, "id", "")
        return "loop" in name
    if isinstance(receiver, ast.Attribute):
        return "loop" in receiver.attr.lower()
    return False


def check(file: SourceFile):
    # Only a discarded task counts: an expression statement. An assigned task already has an owner.
    for node in file.of(ast.Expr):
        if not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        if isinstance(func, ast.Attribute) and func.attr in _TASK_FACTORIES and _receiver_is_unowned(func):
            yield node.lineno, f"{ast.unparse(func)}(...) discarded"


RULE = Rule(
    id="ASYNC-3/create-task",
    title="unowned asyncio task",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Detached work goes through `fire_and_forget(coro, description=...)` "
        "(agentflow_core.utils.async_tasks); sibling "
        "lifetimes use `asyncio.TaskGroup`; otherwise keep and await the task."
    ),
    example="agentflow_core/llm/litellm_service.py:1616",
)
