"""Shared AST detectors for the querying and transaction rules (rulebook QRY-1, QRY-3 and QRY-4).

Each ``rules/qry_*.py`` file wraps one of these in a ``Visitor``; where a rule applies (which directories, which
modules own the construct) is that rule's ``scope``, not logic here. The detectors are pure: no imports of the code
under check, no I/O.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules.engine.api import SourceFile

Hit = tuple[int, str]

# Calls that open (and own) a fresh session.
_OPENERS = frozenset({"async_session_factory", "get_async_session"})
# Helpers that join the caller's session or open one; using any of them marks a module as converted.
_SCOPE_HELPERS = frozenset({"session_scope", "write_scope", "tenant_session_scope", "tenant_write_scope"})

_TIMEOUT_SETTING = re.compile(r"\b(statement_timeout|lock_timeout|idle_in_transaction_session_timeout)\b")
_PROFILE_CALLS = frozenset({"apply_profile", "apply_profile_asyncpg"})
# Both spellings of a transaction-local hnsw setting: `SET LOCAL hnsw.x = ..` and `set_config('hnsw.x', .., true)`.
_HNSW_SET = re.compile(r"SET\s+LOCAL\s+hnsw\.|set_config\(\s*'hnsw\.", re.IGNORECASE)
# A literal `OFFSET 0` is a planner fence (it keeps a subquery from being flattened), not pagination.
_SQL_OFFSET = re.compile(r"\bOFFSET\s+(?::|\$|\{|%\(|(?!0\b)\d)")
_PAGE_NAMES = re.compile(r"(^|_)(page|offset)(_|$)|^start_(idx|index)$")
_LIST_ROUTE_PARAMS = frozenset({"limit", "cursor", "page_size", "before", "after", "max_results"})
_GETTER_PREFIXES = ("get_", "load_", "fetch_", "read_", "find_")


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _receiver_name(func: ast.expr) -> str:
    if not isinstance(func, ast.Attribute):
        return ""
    value = func.value
    if isinstance(value, ast.Call):
        value = value.func
    if isinstance(value, ast.Attribute):
        return value.attr
    if isinstance(value, ast.Name):
        return value.id
    return ""


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """Nodes of ``function``'s own body, not of functions or classes nested in it."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _param_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = function.args
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


_ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "websocket", "api_route"})


def _is_route_handler(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A FastAPI route handler is boundary code: it opens the request's session and passes it down."""
    for decorator in function.decorator_list:
        func = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _ROUTE_METHODS
            and isinstance(func.value, ast.Name)
            and ("router" in func.value.id or func.value.id == "app")
        ):
            return True
    return False


def _is_session_open(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_name(node.func) in _OPENERS


# ------------------------------------------------------------------------------------------------- QRY-1


def _session_opens(tree: ast.Module) -> Iterator[tuple[ast.AsyncFunctionDef, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            opens = sum(1 for child in _own_nodes(node) if _is_session_open(child))
            if opens:
                yield node, opens


def session_open(file: SourceFile) -> Iterator[Hit]:
    """QRY-1: async functions that open their own session with no ``session`` parameter.

    A function that takes a session parameter (any name containing ``session``) may open one through
    ``session_scope`` when the caller passed none; that is the sanctioned shape. A function with no such parameter
    that calls ``async_session_factory()`` or ``get_async_session()`` cannot join its caller's transaction, so a
    composition of N of them costs N checkouts. Route handlers are the boundary and may open the request's session.
    """
    for node, _opens in _session_opens(file.tree):
        if not _is_route_handler(node) and not any("session" in name for name in _param_names(node)):
            yield node.lineno, f"{node.name}() opens its own session; take `session`"


def mixed_session_styles(file: SourceFile) -> Iterator[Hit]:
    """QRY-1: a module that uses a scope helper and still opens raw sessions elsewhere.

    Calling any of ``session_scope``, ``write_scope``, ``tenant_session_scope`` or ``tenant_write_scope`` marks the
    module as converted; after that it must not call ``async_session_factory()`` or ``get_async_session()``. A module
    with raw opens and no helper is not converted yet; ``QRY-1/session-open`` covers it.
    """
    helpers = sorted({name for call in file.of(ast.Call) if (name := _call_name(call.func)) in _SCOPE_HELPERS})
    if not helpers:
        return
    raw_opens = sum(opens for _node, opens in _session_opens(file.tree))
    if raw_opens:
        yield 1, f"module mixes {'/'.join(helpers)} with {raw_opens} raw session open(s)"


# ------------------------------------------------------------------------------------------------- QRY-4


def _string_constants(tree: ast.Module) -> Iterator[tuple[ast.Constant, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node, node.value


def offsets(file: SourceFile) -> list[Hit]:
    tree = file.tree
    """QRY-4: OFFSET pagination, as ``.offset(...)`` or SQL text ``OFFSET :x``."""
    found: dict[int, Hit] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "offset":
            # `.offset(0)` is a no-op, not pagination.
            if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 0:
                continue
            found[node.lineno] = (node.lineno, ".offset(...) pagination; use a keyset cursor")
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            # An f-string's literal parts, with each interpolation standing in as a placeholder.
            text = "".join(
                v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values
            )
        else:
            continue
        if _SQL_OFFSET.search(text):
            found.setdefault(node.lineno, (node.lineno, "SQL OFFSET pagination; use a keyset cursor"))
    return sorted(found.values())


def _route_decorator(decorator: ast.expr) -> ast.Call | None:
    if (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "get"
        and isinstance(decorator.func.value, ast.Name)
        and ("router" in decorator.func.value.id or decorator.func.value.id == "app")
    ):
        return decorator
    return None


def _is_list_type(node: ast.expr | None) -> bool:
    if isinstance(node, ast.Subscript):
        base = node.value
        name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        return name in {"list", "List", "Sequence"}
    return False


def list_routes(file: SourceFile) -> list[Hit]:
    """QRY-4: GET routes that return a bare list must take ``limit`` or ``cursor``."""
    tree = file.tree
    found: list[Hit] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            route = _route_decorator(decorator)
            if route is None:
                continue
            response_model = next((kw.value for kw in route.keywords if kw.arg == "response_model"), None)
            if not (_is_list_type(response_model) or _is_list_type(node.returns)):
                continue
            if _param_names(node) & _LIST_ROUTE_PARAMS:
                continue
            path = route.args[0].value if route.args and isinstance(route.args[0], ast.Constant) else "?"
            found.append((node.lineno, f"GET {path!s} returns a list with no limit or cursor"))
    return found


def _loop_bodies(tree: ast.Module) -> Iterator[tuple[ast.AST, list[ast.AST]]]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            yield node, list(node.body)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            yield node, [node.elt]
        elif isinstance(node, ast.DictComp):
            yield node, [node.key, node.value]


def _per_item_helper(call: ast.Call) -> bool:
    name = _call_name(call.func)
    receiver = _receiver_name(call.func)
    return name.startswith(_GETTER_PREFIXES) and receiver.lower().endswith("service")


def per_item_awaits(file: SourceFile) -> list[Hit]:
    """QRY-4: ``await <x>Service.get_*`` per item in a loop or comprehension; batch it with a bulk read."""
    tree = file.tree
    found: dict[int, Hit] = {}
    for loop, body in _loop_bodies(tree):
        if _is_retry_loop(loop):
            continue
        for root in body:
            stack = [root]
            while stack:
                node = stack.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                if isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and _per_item_helper(node.value):
                    found[node.lineno] = (
                        node.lineno,
                        f"await {ast.unparse(node.value.func)}(...) per item; use a bulk read on one session",
                    )
                stack.extend(ast.iter_child_nodes(node))
    return sorted(found.values())


def _is_retry_loop(loop: ast.AST) -> bool:
    """``for _ in range(n)`` discards its index: it re-reads the same thing up to n times, not once per item."""
    return (
        isinstance(loop, (ast.For, ast.AsyncFor))
        and isinstance(loop.target, ast.Name)
        and loop.target.id == "_"
        and isinstance(loop.iter, ast.Call)
        and isinstance(loop.iter.func, ast.Name)
        and loop.iter.func.id == "range"
    )


def _page_name(node: ast.expr | None) -> bool:
    if node is None:
        return False
    return any(isinstance(child, ast.Name) and _PAGE_NAMES.search(child.id) for child in ast.walk(node))


def python_pagination(file: SourceFile) -> list[Hit]:
    """QRY-4: endpoints slicing a loaded list with page/offset variables; paginate in SQL."""
    tree = file.tree
    return [
        (node.lineno, f"{ast.unparse(node)} pages in Python; paginate in SQL")
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Slice)
        and (_page_name(node.slice.lower) or _page_name(node.slice.upper))
    ]


# ------------------------------------------------------------------------------------------------- QRY-3


def _docstring_ids(tree: ast.Module) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def db_timeout_literals(file: SourceFile) -> list[Hit]:
    """QRY-3: Postgres timeouts are spelled only in the module that owns them (``bounded_transaction.py``)."""
    found: list[Hit] = []
    docstrings = _docstring_ids(file.tree)
    for constant, text in _string_constants(file.tree):
        if id(constant) in docstrings:
            continue
        match = _TIMEOUT_SETTING.search(text)
        # A bare setting name (e.g. a dict key) is not SQL; flag text that sets or reads the setting.
        if match and ("set_config" in text or "SET" in text.upper().split(match.group(1))[0]):
            found.append((constant.lineno, f"hand-set {match.group(1)}; use apply_profile()"))
    return found


def hnsw_without_timeout(file: SourceFile) -> list[Hit]:
    """QRY-3: a function that sets ``SET LOCAL hnsw.*`` must also bound the statement."""
    found: list[Hit] = []
    for node in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        texts = [
            child.value
            for child in _own_nodes(node)
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
        ]
        bounded = any("statement_timeout" in text for text in texts) or any(
            isinstance(child, ast.Call) and _call_name(child.func) in _PROFILE_CALLS for child in _own_nodes(node)
        )
        if not bounded and any(_HNSW_SET.search(text) for text in texts):
            found.append((node.lineno, f"{node.name}() sets hnsw.* with no statement bound"))
    return found
