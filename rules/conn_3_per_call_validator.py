"""CONN-3/per-call-validator: schema validators and pydantic TypeAdapters are built once, not on every call."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_CACHING_DECORATORS = frozenset({"cache", "lru_cache", "cached_property"})
_SCHEMA_VALIDATOR_BUILDERS = frozenset({"mcp_schema_validator"})


def _decorator_name(node: ast.expr) -> str:
    return call_name(node.func if isinstance(node, ast.Call) else node)


def _locals(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Names bound inside ``function`` (parameters, assignments, loop targets, imports, nested definitions)."""
    bound = {arg.arg for arg in ast.walk(function.args) if isinstance(arg, ast.arg)}
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not function:
            bound.add(node.name)
    return bound


def check(file: SourceFile):
    reported: set[int] = set()
    for function in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        if any(_decorator_name(decorator) in _CACHING_DECORATORS for decorator in function.decorator_list):
            continue
        local = _locals(function)
        for node in ast.walk(function):
            if not isinstance(node, ast.Call) or id(node) in reported:
                continue
            name = call_name(node.func)
            if name == "TypeAdapter" and node.args:
                names = {n.id for n in ast.walk(node.args[0]) if isinstance(n, ast.Name)}
                if names & local:
                    continue  # a type only known at call time; cache it by type if it is hot
                reported.add(id(node))
                yield node.lineno, f"TypeAdapter({ast.unparse(node.args[0])}) built per call in {function.name}"
            elif name in _SCHEMA_VALIDATOR_BUILDERS and function.name != "__init__":
                reported.add(id(node))
                yield node.lineno, f"{name}(...) built per call in {function.name}"


RULE = Rule(
    id="CONN-3/per-call-validator",
    title="validator or TypeAdapter built on every call",
    detector=Visitor(check),
    waivers="none",
    scope=PRODUCTION,
    fix=(
        "Build a TypeAdapter over a static type once at module level (`_X_ADAPTER = TypeAdapter(X)`), or behind "
        "@functools.cache when the type must be imported lazily. Compile an MCP tool's JSON-Schema validators once "
        "where the tool is loaded (McpTool.__init__), not per call."
    ),
    example="agentflow_core/tools/mcp_runtime.py:507",
    rationale=(
        "TypeAdapter construction builds a pydantic-core schema, and mcp_schema_validator re-runs the JSON-Schema "
        "metaschema check: both cost far more than the validation itself and repeated on every request or tool call."
    ),
)
