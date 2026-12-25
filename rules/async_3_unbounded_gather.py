"""ASYNC-3/unbounded-gather: ``asyncio.gather(*X)`` over data-sized input with no concurrency bound.

``X`` counts as data-sized when it is a comprehension or generator, a list built by appending in a loop, or a
dict's ``.values()`` filled in a loop or by a comprehension, and what it iterates is not fixed. Fixed means: a
literal tuple/list/set, an UPPER_CASE module constant, ``range(<literal or CONSTANT>)``, a slice
(``items[i:i + N]``), a local assigned only such capped values (or ``min(...)``), or the target of an enclosing
``for`` (one batch of a batched loop). A gather over literal awaitables (``gather(a(), b())``) has no star and is
never flagged; ``(t for t in X)`` is judged by ``X``.

The gather is bounded, and not flagged, when its function (or any function it is nested in) creates a semaphore or
enters one (``async with sem``), or when the comprehension calls a function of this module that enters one. A name
the rule cannot trace inside the function (a parameter, ``list(self._tasks)``) is not flagged: draining tasks someone
else owns is not a fan-out, and neither is a teardown that gathers the tasks it just cancelled
(``for t in X: t.cancel()``). ``agentflow_core/utils/async_tasks.py`` owns ``bounded_gather`` and is exempt.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_HELPER = "agentflow_core/utils/async_tasks.py"
_SEMAPHORE_NAME = re.compile(r"sem(aphore)?|gate|limiter|slots?|capacity|concurrency", re.IGNORECASE)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COPIES = frozenset({"sorted", "list", "tuple", "set", "frozenset"})
_GROW = frozenset({"append", "extend", "add", "update", "insert", "setdefault"})


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _ancestors(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> Iterator[ast.AST]:
    while node in parents:
        node = parents[node]
        yield node


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    return next((a for a in _ancestors(node, parents) if isinstance(a, _FUNCTIONS)), None)


def _is_constant_name(node: ast.expr) -> bool:
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return bool(name) and name.isupper()


def _bounded_value(node: ast.expr) -> bool:
    """A value whose size the code caps: a slice (``rows[i:i + N]``), ``min(...)``, a literal or a constant.

    A copy of a constant (``sorted(CONSTANT)``, ``list(CONSTANT)``) is as fixed as the constant.
    """
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
        return True
    if isinstance(node, ast.Call) and call_name(node.func) == "min":
        return True
    if isinstance(node, ast.Call) and call_name(node.func) in _COPIES and node.args:
        return all(_bounded_value(arg) for arg in node.args)
    if isinstance(node, ast.Constant) or _is_constant_name(node):
        return True
    return isinstance(node, (ast.Tuple, ast.List, ast.Set)) and not any(
        isinstance(element, ast.Starred) for element in node.elts
    )


def _fixed_iterable(node: ast.expr, loop_targets: set[str], capped: frozenset[str] = frozenset()) -> bool:
    """True when iterating ``node`` yields a number of items fixed by the code, not by data.

    ``capped`` names locals whose every assignment is a capped value (see ``_bounded_value``).
    """
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return not any(isinstance(element, ast.Starred) for element in node.elts)
    if isinstance(node, ast.Dict):
        return None not in node.keys
    if _is_constant_name(node):
        return True
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):  # items[i:i + BATCH]
        return True
    if isinstance(node, ast.Name) and (node.id in loop_targets or node.id in capped):  # one batch of a batched loop
        return True
    if isinstance(node, ast.Call):
        name = call_name(node.func)
        if name == "range" and node.args:
            return all(
                isinstance(a, ast.Constant) or _is_constant_name(a) or (isinstance(a, ast.Name) and a.id in capped)
                for a in node.args
            )
        if name in {"enumerate", "zip", "sorted", "reversed", "list", "tuple", "set"} and node.args:
            return all(_fixed_iterable(arg, loop_targets, capped) for arg in node.args)
        if name in {"items", "values", "keys"} and isinstance(node.func, ast.Attribute):
            return _is_constant_name(node.func.value)
    return False


def _names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _loop_targets(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> set[str]:
    """Names bound by the ``for`` loops (and comprehensions) that enclose ``node`` inside its function."""
    names: set[str] = set()
    for ancestor in _ancestors(node, parents):
        if isinstance(ancestor, _FUNCTIONS):
            break
        if isinstance(ancestor, (ast.For, ast.AsyncFor)):
            names |= _names(ancestor.target)
    return names


def _capped(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> frozenset[str]:
    """Locals of ``node``'s function whose every assignment is a capped value (a slice, ``min(...)``, a literal)."""
    scope = _enclosing_function(node, parents)
    if scope is None:
        return frozenset()
    values: dict[str, list[ast.expr]] = {}
    grown: set[str] = set()
    for child in ast.walk(scope):
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in _GROW:
            grown |= {child.func.value.id} if isinstance(child.func.value, ast.Name) else set()
        elif isinstance(child, ast.AugAssign) and isinstance(child.target, ast.Name):
            grown.add(child.target.id)
        elif isinstance(child, (ast.Assign, ast.AnnAssign)) and child.value is not None:
            targets = child.targets if isinstance(child, ast.Assign) else [child.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(child.value)
    return frozenset(
        name for name, assigned in values.items() if name not in grown and all(_bounded_value(v) for v in assigned)
    )


def _comprehension_unbounded(node: ast.expr, parents: dict[ast.AST, ast.AST]) -> bool:
    assert isinstance(node, _COMPREHENSIONS)
    targets, capped = _loop_targets(node, parents), _capped(node, parents)
    return not all(_fixed_iterable(generator.iter, targets, capped) for generator in node.generators)


def _loop_unbounded(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """``node`` runs once per item of a data-sized loop."""
    capped = _capped(node, parents)
    for ancestor in _ancestors(node, parents):
        if isinstance(ancestor, _FUNCTIONS):
            return False
        if isinstance(ancestor, ast.While):
            return True
        if isinstance(ancestor, (ast.For, ast.AsyncFor)) and not _fixed_iterable(
            ancestor.iter, _loop_targets(ancestor, parents), capped
        ):
            return True
        if isinstance(ancestor, _COMPREHENSIONS) and _comprehension_unbounded(ancestor, parents):
            return True
    return False


def _passes_through(node: ast.expr) -> ast.expr | None:
    """``(t for t in X)`` / ``(c for _, c in X)`` starts nothing itself: it re-yields what ``X`` holds. Returns X."""
    if not isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)) or len(node.generators) != 1:
        return None
    element = node.elt
    if isinstance(element, ast.Call) and call_name(element.func) == "cast" and len(element.args) == 2:
        element = element.args[1]
    if isinstance(element, ast.Name) and element.id in _names(node.generators[0].target):
        return node.generators[0].iter
    return None


def _unbounded_name(name: str, scope: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """``name`` (a list, set or dict local to ``scope``) is filled per item of data-sized input."""
    for node in ast.walk(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name:
                    if isinstance(node.value, _COMPREHENSIONS) and _comprehension_unbounded(node.value, parents):
                        return True
                elif (  # tasks[key] = create_task(...) once per item of a data-sized loop
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == name
                    and _loop_unbounded(node, parents)
                ):
                    return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _GROW:
            owner = node.func.value
            if isinstance(owner, ast.Name) and owner.id == name and _loop_unbounded(node, parents):
                return True
    return False


def _cancelled(star: ast.expr, scope: ast.AST | None) -> bool:
    """The gather drains tasks this function cancels (``for t in X: t.cancel()``): a teardown, not a fan-out."""
    name = ast.unparse(star)
    if isinstance(star, ast.Call) and isinstance(star.func, ast.Attribute) and star.func.attr == "values":
        name = ast.unparse(star.func.value)
    for node in ast.walk(scope) if scope is not None else ():
        if isinstance(node, (ast.For, ast.AsyncFor)) and ast.unparse(node.iter) in {name, f"{name}.values()"}:
            targets = _names(node.target)
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and call_name(call.func) == "cancel" and _receiver_in(call, targets):
                    return True
    return False


def _receiver_in(call: ast.Call, names: set[str]) -> bool:
    func = call.func
    return isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in names


def _unbounded(star: ast.expr, scope: ast.AST | None, parents: dict[ast.AST, ast.AST]) -> str:
    """Why the starred argument is data-sized, or "" when it is fixed or untraceable."""
    source = _passes_through(star)
    if source is not None:  # awaiting what another collection already holds: judge that collection
        return _unbounded(source, scope, parents)
    if isinstance(star, _COMPREHENSIONS):
        return "a comprehension over data-sized input" if _comprehension_unbounded(star, parents) else ""
    if isinstance(star, ast.IfExp):
        return _unbounded(star.body, scope, parents) or _unbounded(star.orelse, scope, parents)
    if scope is None:
        return ""
    if isinstance(star, ast.Name) and _unbounded_name(star.id, scope, parents):
        return f"`{star.id}`, filled per item of data-sized input"
    if (
        isinstance(star, ast.Call)
        and call_name(star.func) == "values"
        and isinstance(star.func, ast.Attribute)
        and isinstance(star.func.value, ast.Name)
        and _unbounded_name(star.func.value.id, scope, parents)
    ):
        return f"`{ast.unparse(star)}`, filled per item of data-sized input"
    return ""


def _enters_semaphore(scope: ast.AST) -> bool:
    for node in ast.walk(scope):
        if isinstance(node, ast.Call) and call_name(node.func) in {"Semaphore", "BoundedSemaphore"}:
            return True
        if isinstance(node, ast.AsyncWith):
            for item in node.items:
                expr = item.context_expr
                expr = expr.func if isinstance(expr, ast.Call) else expr
                text = ast.unparse(expr)
                if _SEMAPHORE_NAME.search(text):
                    return True
    return False


def _bounded_functions(tree: ast.Module) -> set[str]:
    """Functions and methods of this module that enter a semaphore themselves."""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _enters_semaphore(node)
    }


def _calls_bounded(star: ast.expr, bounded: set[str]) -> bool:
    if isinstance(star, ast.IfExp):
        return _calls_bounded(star.body, bounded) and _calls_bounded(star.orelse, bounded)
    if not isinstance(star, _COMPREHENSIONS):
        return False
    element = star.elt if not isinstance(star, ast.DictComp) else star.value
    return isinstance(element, ast.Call) and call_name(element.func) in bounded


def _is_gather(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == "gather" and ast.unparse(func.value) in {"asyncio", "aio"}
    return isinstance(func, ast.Name) and func.id == "gather"


def check(file: SourceFile):
    if "gather" not in file.source:
        return
    parents = _parents(file.tree)
    bounded: set[str] | None = None
    for node in file.of(ast.Call):
        if not _is_gather(node):
            continue
        for argument in node.args:
            if not isinstance(argument, ast.Starred):
                continue
            scope = _enclosing_function(node, parents)
            reason = _unbounded(argument.value, scope, parents)
            if not reason or _cancelled(argument.value, scope):
                continue
            functions = [a for a in _ancestors(node, parents) if isinstance(a, _FUNCTIONS)]
            if any(_enters_semaphore(function) for function in functions):
                continue
            bounded = _bounded_functions(file.tree) if bounded is None else bounded
            if _calls_bounded(argument.value, bounded):
                continue
            yield node.lineno, f"asyncio.gather(*...) over {reason}, with no concurrency bound"
            break


RULE = Rule(
    id="ASYNC-3/unbounded-gather",
    title="asyncio.gather over data-sized input without a concurrency bound",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=[_HELPER]),
    fix=(
        "Bound the fan-out: `await bounded_gather(*(load(r) for r in rows), max_concurrent=N)` "
        "(agentflow_core.utils.async_tasks; N defaults to settings.SEMAPHORE_LIMIT), or wrap each call in "
        "`async with semaphore:` with a named `asyncio.Semaphore(<CONSTANT>)`. If the input is fixed by code, iterate "
        "a literal tuple or an UPPER_CASE constant. If the work is a per-row query, batch it into one query instead "
        "(QRY-4): a gather does not fix an N+1."
    ),
    example="agentflow_core/knowledge/multi_kb_search.py:189",
    waiver_cases={
        "capped-upstream": (
            "the input is already capped by an admission limit the gather cannot see (claimed job capacity, a "
            "validated maximum list length); the waiver names the limit"
        ),
    },
    rationale=(
        "A gather over data-sized input starts one coroutine per row at once: one database connection, provider call "
        "or socket each, so a large tenant exhausts the connection pool or trips provider rate limits for everyone."
    ),
)
