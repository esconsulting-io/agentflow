"""ASYNC-3/module-global-state: mutable module-level state in production code.

Two shapes count, one finding each:

- a ``global NAME`` statement inside a function (the function rebinds module state);
- a module-level container that the module mutates from a function. Containers: a ``dict``/``list``/``set``
  literal or comprehension, or ``dict()``, ``list()``, ``set()``, ``defaultdict()``, ``OrderedDict()``,
  ``Counter()``, ``deque()`` or a weak-reference container. Mutations: ``NAME[k] = v``, ``NAME[k] += v``,
  ``del NAME[k]``, or a mutating method such as ``.append``, ``.add``, ``.update``, ``.setdefault``, ``.pop`` or
  ``.clear``. The finding is on the definition.

Only mutation inside a function counts: a loop at module level that fills a table while the module imports is
building a constant. A container that is never mutated by a function of its module is a constant and is fine.
Mutation from another module (``mod.X[k] = v``) is not traced.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules._ast import call_name
from rules.engine.api import Rule, SourceFile, Visitor

_CONTAINER_CALLS = frozenset(
    {
        "dict",
        "list",
        "set",
        "defaultdict",
        "OrderedDict",
        "Counter",
        "deque",
        "WeakValueDictionary",
        "WeakKeyDictionary",
        "WeakSet",
    }
)
_MUTATORS = frozenset(
    {
        "append",
        "appendleft",
        "extend",
        "extendleft",
        "insert",
        "add",
        "update",
        "setdefault",
        "pop",
        "popitem",
        "popleft",
        "remove",
        "discard",
        "clear",
        "move_to_end",
        "sort",
        "reverse",
        "difference_update",
        "intersection_update",
        "symmetric_difference_update",
    }
)
_LITERALS = (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)


def _is_container(value: ast.expr | None) -> bool:
    if isinstance(value, _LITERALS):
        return True
    return isinstance(value, ast.Call) and call_name(value.func) in _CONTAINER_CALLS


def _module_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Top-level statements, looking inside module-level ``if``/``try``/``with`` blocks (not functions or classes)."""
    for node in body:
        yield node
        if isinstance(node, ast.If):
            yield from _module_statements(node.body)
            yield from _module_statements(node.orelse)
        elif isinstance(node, ast.Try):
            for block in (node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)):
                yield from _module_statements(block)
        elif isinstance(node, ast.With):
            yield from _module_statements(node.body)


def _module_containers(tree: ast.Module) -> dict[str, int]:
    """Module-level names bound to a mutable container, with the line of their first such binding."""
    found: dict[str, int] = {}
    for node in _module_statements(tree.body):
        if isinstance(node, ast.Assign) and _is_container(node.value):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and _is_container(node.value) and isinstance(node.target, ast.Name):
            targets = [node.target]
        else:
            continue
        for target in targets:
            found.setdefault(target.id, node.lineno)
    return found


def _mutated_name(node: ast.AST) -> tuple[str, int] | None:
    """``NAME`` and the line when ``node`` mutates the container bound to ``NAME`` in place."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS:
        owner = node.func.value
        if isinstance(owner, ast.Subscript):  # NAME[k].append(v): the state inside the container changes
            owner = owner.value
        if isinstance(owner, ast.Name):
            return owner.id, node.lineno
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        targets = [node.target]
    elif isinstance(node, ast.Delete):
        targets = node.targets
    line = getattr(node, "lineno", 0)
    for target in targets:
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            return target.value.id, line
    if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):  # NAME |= {...}; NAME += [...]
        return node.target.id, line
    return None


def _shadowed(tree: ast.Module) -> dict[ast.AST, set[str]]:
    """Per function: the names it binds locally (parameters and assignments) without declaring them ``global``."""
    local: dict[ast.AST, set[str]] = {}
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        args = function.args
        names = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if a}
        declared: set[str] = set()
        for node in ast.walk(function):
            if isinstance(node, ast.Global):
                declared.update(node.names)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
        local[function] = names - declared
    return local


def check(file: SourceFile):
    tree = file.tree
    for node in file.of(ast.Global):
        yield node.lineno, f"`global {', '.join(node.names)}` rebinds module state from a function"

    containers = _module_containers(tree)
    if not containers:
        return
    shadowed = _shadowed(tree)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    first_mutation: dict[str, int] = {}
    for node in file.nodes:
        hit = _mutated_name(node)
        if hit is None or hit[0] not in containers or hit[0] in first_mutation:
            continue
        name, line = hit
        scope = node
        while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scope = parents[scope]
        if scope not in shadowed:  # module or class body: building the value while the module imports
            continue
        if name in shadowed[scope]:  # a local of the same name, not the module's container
            continue
        first_mutation[name] = line
    for name, line in sorted(first_mutation.items(), key=lambda item: containers[item[0]]):
        yield containers[name], f"module-level `{name}` is mutated at line {line}"


RULE = Rule(
    id="ASYNC-3/module-global-state",
    title="mutable module-level state",
    detector=Visitor(check),
    mode="block",
    fix=(
        "Give the state an owner with a lifetime: an instance created in the app lifespan and passed in (or held on "
        "`app.state`), a `ContextVar` for per-request/per-task values, or a bounded cache object "
        "(`cachetools.TTLCache`/`LRUCache`) owned by a class, with a lock when coroutines or threads share it. A "
        "registry filled by decorators at import time should freeze after import. Never `global` from a function."
    ),
    example="agentflow_core/llm/capacity.py:21",
    rationale=(
        "Module state outlives requests and tenants: it leaks data across tenants, grows without bound (the OAuth "
        "refresh-lock map), races between coroutines and threads, and makes tests order-dependent because nothing "
        "resets it."
    ),
    waiver_cases={
        "import-time-registry": (
            "filled only while modules import (decorators or registration calls at import time) and read-only after "
            "startup"
        ),
        "locked-bounded-cache": (
            "a process-wide cache whose every mutation holds an explicit lock and whose size is bounded or pruned"
        ),
        "process-singleton": (
            "a `global` holding one process-wide object (a thread pool, a backend) that is not bound to an event loop "
            "and carries no per-request state; the waiver names its reset hook (`reset=<function>`) and "
            "ASYNC-3/process-singleton-contract checks the hook resets it and that creation cannot race"
        ),
    },
)
