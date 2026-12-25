"""ASYNC-3/process-singleton-contract: a ``process-singleton`` waiver of ASYNC-3/module-global-state is checked.

The waiver ``# allow[ASYNC-3/module-global-state:process-singleton]: <why>; reset=<hook>`` is accepted only for a
``global`` statement, and only when the code backs it up:

- ``reset=<hook>`` names a module-level function of the same file that declares every waived name ``global`` and
  resets each one: assigns it ``None``/``False``/``0``/``""``, or calls its ``close``/``aclose``/``shutdown``. A
  missing hook, or one that leaves a name set, is a finding.
- first creation cannot race between coroutines: in an ``async def``, an assignment of a non-constant value to a
  waived name must sit inside a ``with``/``async with`` block (a lock) or come before the function's first ``await``.
  A bare ``if _x is None: _x = await make()`` is a finding; hold a lock or create the object at startup.

Per-event-loop objects and per-request state do not qualify at all: give them a lifespan owner instead.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules.engine.api import Rule, SourceFile, Visitor

_WAIVER = re.compile(r"#\s*allow\[ASYNC-3/module-global-state:process-singleton\](?P<reason>.*)$")
_HOOK = re.compile(r"\breset=(?P<hook>[A-Za-z_][A-Za-z0-9_]*)")
_CLOSERS = frozenset({"close", "aclose", "shutdown"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SUSPENDS = (ast.Await, ast.AsyncWith, ast.AsyncFor)


def _module_functions(body: list[ast.stmt]) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in body:
        if isinstance(node, _FUNCTIONS):
            yield node
        elif isinstance(node, (ast.If, ast.Try)):
            yield from _module_functions(node.body)
            yield from _module_functions(node.orelse)


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """Nodes of ``function`` itself, not of functions or lambdas nested in it."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (*_FUNCTIONS, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _assigned(node: ast.AST) -> list[tuple[str, ast.expr | None]]:
    """``(name, value)`` for each plain name ``node`` binds; ``value`` is ``None`` when it is not known."""
    if isinstance(node, ast.Assign):
        pairs: list[tuple[str, ast.expr | None]] = []
        for target in node.targets:
            if isinstance(target, ast.Name):
                pairs.append((target.id, node.value))
            elif isinstance(target, ast.Tuple):
                values = node.value.elts if isinstance(node.value, ast.Tuple) else [None] * len(target.elts)
                pairs.extend((t.id, v) for t, v in zip(target.elts, values, strict=False) if isinstance(t, ast.Name))
        return pairs
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
        return [(node.target.id, node.value if isinstance(node, ast.AnnAssign) else None)]
    return []


def _resets(hook: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    declared = {name for node in _own_nodes(hook) if isinstance(node, ast.Global) for name in node.names}
    reset: set[str] = set()
    for node in _own_nodes(hook):
        for name, value in _assigned(node):
            if isinstance(value, ast.Constant) and not value.value:
                reset.add(name)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _CLOSERS
            and isinstance(node.func.value, ast.Name)
        ):
            reset.add(node.func.value.id)
    return reset & declared


def _waived_line(file: SourceFile, comment_line: int) -> int:
    """The code line a waiver comment covers: its own line, or the first non-comment line below it."""
    index = comment_line - 1
    while index < len(file.lines) and file.lines[index].strip().startswith("#"):
        index += 1
    return index + 1


def _races(function: ast.AsyncFunctionDef, names: set[str]) -> int | None:
    """The line of an assignment to ``names`` at or after an ``await`` outside any ``with`` block, if any."""
    parents = {child: node for node in ast.walk(function) for child in ast.iter_child_nodes(node)}
    suspends = [node.lineno for node in _own_nodes(function) if isinstance(node, _SUSPENDS)]
    if not suspends:
        return None
    first_suspend = min(suspends)
    for node in _own_nodes(function):
        for name, value in _assigned(node):
            if name not in names or isinstance(value, ast.Constant):
                continue
            scope = parents.get(node)
            locked = False
            while scope is not None and scope is not function:
                if isinstance(scope, (ast.With, ast.AsyncWith)):
                    locked = True
                    break
                scope = parents.get(scope)
            if not locked and node.lineno >= first_suspend:  # type: ignore[attr-defined]
                return node.lineno  # type: ignore[attr-defined]
    return None


def check(file: SourceFile):
    waivers = [(number, match) for number, line in enumerate(file.lines, 1) if (match := _WAIVER.search(line))]
    if not waivers:
        return
    functions = {function.name: function for function in _module_functions(file.tree.body)}
    globals_by_line = {node.lineno: node for node in file.of(ast.Global)}
    parents = {child: node for node in file.nodes for child in ast.iter_child_nodes(node)}
    for number, match in waivers:
        line = _waived_line(file, number)
        statement = globals_by_line.get(line)
        if statement is None:
            yield number, "a `process-singleton` waiver covers only a `global` statement"
            continue
        hook_match = _HOOK.search(match.group("reason"))
        if hook_match is None:
            yield number, "a `process-singleton` waiver names its reset hook: `reset=<function>`"
            continue
        hook = functions.get(hook_match.group("hook"))
        if hook is None:
            yield number, f"reset hook `{hook_match.group('hook')}` is not a module-level function of this file"
            continue
        missing = sorted(set(statement.names) - _resets(hook))
        if missing:
            yield number, f"reset hook `{hook.name}` does not reset {', '.join(f'`{name}`' for name in missing)}"
            continue
        owner = parents.get(statement)
        while owner is not None and not isinstance(owner, _FUNCTIONS):
            owner = parents.get(owner)
        if isinstance(owner, ast.AsyncFunctionDef):
            racing = _races(owner, set(statement.names))
            if racing is not None:
                yield number, f"first creation at line {racing} follows an `await` without a lock"


RULE = Rule(
    id="ASYNC-3/process-singleton-contract",
    title="process-singleton waivers name a working reset hook and create race-free",
    detector=Visitor(check),
    waivers="none",
    fix=(
        "Name the hook that tears the singleton down (`reset=close_thing`) and make it assign every waived name "
        "back to `None` (or close it). In an `async def`, create the object under a lock or at startup, before any "
        "`await`. If the object belongs to one event loop or carries per-request state, it is not a process "
        "singleton: give it a lifespan owner instead of a waiver."
    ),
    example="agentflow_core/tools/tool_pool.py:69",
    rationale=(
        "A process-singleton waiver is only safe when tests and shutdown can put the module back to its initial "
        "state and two coroutines cannot both create the object; the waiver text alone proves neither."
    ),
)
