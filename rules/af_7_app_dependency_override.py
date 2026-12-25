"""AF-7/app-dependency-override: a test writes the global app's ``dependency_overrides`` by hand.

``agentflow_core.app.asgi.app`` is one object for the whole worker. An override a test
installs and forgets (or removes with
``pop`` after an earlier test's override was in place) authenticates or fakes a dependency for every later test, so
results depend on order. Tests install overrides through ``api_client(principal=...)`` / ``act_as`` and
``app_dependency_overrides`` (``tests/fixtures/api_client.py``), which put back exactly what they found. Shared
fixtures under ``tests/fixtures/`` and conftests own their own restore. An app the test builds itself
(``FastAPI()``), or reaches through a client (``client.app``, which may wrap such an app), is out of scope.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from agentflow_core._legacy_names import old_name
from rules.engine.api import TESTS, Rule, SourceFile, Visitor

_GLOBAL_APP_MODULES = frozenset(
    {"agentflow_core.app.asgi", old_name("agentflow_core.app.asgi"), "agentflow_core.main", "main"}
)


def _global_names(file: SourceFile) -> tuple[set[str], set[str]]:
    """Names bound to the global app, and names bound to a module that holds it as ``.app``."""
    apps: set[str] = set()
    modules: set[str] = set()
    for node in file.of(ast.ImportFrom):
        for alias in node.names:
            if node.module in _GLOBAL_APP_MODULES and alias.name == "app":
                apps.add(alias.asname or "app")
            if node.module in {"agentflow_core.app", "app"} and alias.name == "asgi":
                modules.add(alias.asname or "asgi")
    for node in file.of(ast.Import):
        for alias in node.names:
            if alias.name in _GLOBAL_APP_MODULES:
                modules.add(alias.asname or alias.name)
    return apps, modules


def _local_apps(file: SourceFile) -> set[str]:
    local: set[str] = set()
    for node in file.of(ast.Assign):
        func = node.value.func if isinstance(node.value, ast.Call) else None
        if func is not None and (getattr(func, "id", None) or getattr(func, "attr", None)) == "FastAPI":
            local.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return local


def _overrides_receiver(node: ast.AST) -> ast.expr | None:
    """``X`` for an expression ``X.dependency_overrides``."""
    if isinstance(node, ast.Attribute) and node.attr == "dependency_overrides":
        return node.value
    return None


def _assigned_in(function: ast.AST) -> set[str]:
    """Names a function binds by assignment: an app it builds itself (``app = _viewer_app()``) is its own."""
    return {
        target.id
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def check(file: SourceFile) -> Iterator[tuple[int, str]]:
    if "dependency_overrides" not in file.source:
        return
    apps, modules = _global_names(file)
    module_local = _local_apps(file) - apps
    functions = [node for node in file.nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def shared(receiver: ast.expr, line: int) -> bool:
        if isinstance(receiver, ast.Name):
            enclosing = [f for f in functions if f.lineno <= line <= (f.end_lineno or f.lineno)]
            if enclosing and receiver.id in _assigned_in(max(enclosing, key=lambda f: f.lineno)):
                return False
            return receiver.id in apps or receiver.id not in module_local
        if isinstance(receiver, ast.Attribute):
            return isinstance(receiver.value, ast.Name) and receiver.value.id in modules
        return True

    for node in file.nodes:
        receiver: ast.expr | None = None
        how = ""
        line = 0
        if isinstance(node, ast.Assign):
            line = node.lineno
            for target in node.targets:
                if isinstance(target, ast.Subscript) and (found := _overrides_receiver(target.value)) is not None:
                    receiver, how = found, "dependency_overrides[...] = ..."
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            line = node.lineno
            if node.func.attr == "update" and (found := _overrides_receiver(node.func.value)) is not None:
                receiver, how = found, "dependency_overrides.update(...)"
            elif node.func.attr == "setitem" and node.args and (found := _overrides_receiver(node.args[0])):
                receiver, how = found, "setitem(...dependency_overrides...)"
        if receiver is not None and shared(receiver, line):
            yield line, f"{ast.unparse(receiver)}.{how} on the shared app"


RULE = Rule(
    id="AF-7/app-dependency-override",
    title="hand-written override on the shared app",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=TESTS.but(exclude=["tests/fixtures/**", "**/conftest.py"]),
    fix=(
        "Authenticate with `client = api_client(principal=...)` (or `act_as(principal)` for a sync TestClient); "
        "replace any other dependency with `app_dependency_overrides[dep] = fake` "
        "(tests/fixtures/api_client.py). Both restore the overrides when the test ends."
    ),
    example="tests/fixtures/api_client.py:1",
    rationale=(
        "The app is shared by every test in the worker: an override that is not restored authenticates or fakes a "
        "dependency for whichever test runs next."
    ),
)
