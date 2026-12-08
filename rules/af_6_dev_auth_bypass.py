"""AF-6/dev-auth-bypass: a test turns on (or re-states) the local development auth bypass.

With ``DEV_AUTH_BYPASS`` on, a request without a bearer token is the local developer, and the developer is a tenant
admin. A suite that runs with it on authorizes every caller as an admin, so a route missing its permission check
still passes. The root conftest removes it from the test process; a test acts as an explicit principal through
``api_client(principal=...)`` / ``act_as`` and ``admin_principal`` / ``member_principal``
(``tests/fixtures/api_client.py``). A test of the bypass itself requests the ``dev_auth_bypass`` fixture, the only
code in ``tests/`` that switches it.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules.engine.api import TESTS, Rule, SourceFile, Visitor

_FLAG = "DEV_AUTH_BYPASS"
BYPASS_MODULE = "tests/fixtures/dev_auth_bypass.py"
# Calls that write their string-named target: monkeypatch.setattr/setenv/setitem, patch, patch.object, setdefault.
_WRITERS = frozenset({"setattr", "setenv", "setitem", "setdefault", "patch", "object", "dict"})


def _names_flag(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == _FLAG or node.value.endswith(f".{_FLAG}")
    return isinstance(node, ast.Attribute) and node.attr == _FLAG


def _callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def check(file: SourceFile) -> Iterator[tuple[int, str]]:
    if _FLAG not in file.source:
        return
    for node in file.nodes:
        if isinstance(node, ast.Call):
            if _callee(node) in _WRITERS and any(_names_flag(arg) for arg in node.args[:2]):
                yield node.lineno, f"{_callee(node)}(... {_FLAG} ...) switches the dev auth bypass"
            for keyword in node.keywords:
                if keyword.arg == _FLAG:
                    yield keyword.value.lineno, f"{_FLAG}=... passes the dev auth bypass setting"
        elif isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None and _names_flag(key):
                    yield key.lineno, f"{{'{_FLAG}': ...}} passes the dev auth bypass setting"
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if _names_flag(target) or (isinstance(target, ast.Subscript) and _names_flag(target.slice)):
                    yield node.lineno, f"assigns {_FLAG}"


RULE = Rule(
    id="AF-6/dev-auth-bypass",
    title="test switches the dev auth bypass",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=TESTS.but(exclude=[BYPASS_MODULE]),
    fix=(
        "Act as an explicit principal: `client = api_client(principal=admin_principal)` (or `act_as(principal)` for "
        "a sync TestClient) from tests/fixtures/api_client.py, with `admin_principal`, `member_principal` or your "
        "own `authenticated_principal_fixture(...)`. The bypass is off in tests; delete a line that turns it off. "
        f"A test of the bypass itself requests the `dev_auth_bypass` fixture ({BYPASS_MODULE})."
    ),
    example="tests/fixtures/dev_auth_bypass.py:16",
    rationale=(
        "With the bypass on, every unauthenticated request is the local developer and the developer is a tenant "
        "admin, so a route that forgets its permission check passes every test."
    ),
)
