"""Keep runtime module checks independent of the installed import spelling."""

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_ROOTS = {pattern.split("/")[0].removesuffix(".py") for pattern in PRODUCTION.include} | {
    "agentflow_core",
    "framework",
    "app",
    "config",
    "agents",
    "tools",
    "artifacts",
    "connection_providers",
    "content_packs",
    "main",
    "migrations",
    "scripts",
}


def _module_reference(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Call) and call_name(expr.func) == "getattr" and len(expr.args) >= 2:
        attr = expr.args[1]
        return isinstance(attr, ast.Constant) and attr.value in {"__module__", "__name__"}
    name = call_name(expr)
    return (
        name in {"__module__", "__name__", "modules", "module", "package", "name"}
        or name.endswith(("module_name", "package_name"))
        or (isinstance(expr, ast.Attribute) and call_name(expr.value) == "__spec__")
    )


def _literals(expr: ast.expr):
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        if expr.value.partition(".")[0] in _ROOTS:
            yield expr.lineno, f"Literal module name {expr.value!r}"
    elif isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        for item in expr.elts:
            yield from _literals(item)


def check(file: SourceFile):
    for comparison in file.of(ast.Compare):
        operands = [comparison.left, *comparison.comparators]
        if any(_module_reference(expr) for expr in operands):
            for expr in operands:
                yield from _literals(expr)
    for call in file.of(ast.Call):
        if not isinstance(call.func, ast.Attribute) or not call.args:
            continue
        target = call.func.value
        if call_name(target) == "modules" or (
            call.func.attr in {"startswith", "endswith"} and _module_reference(target)
        ):
            yield from _literals(call.args[0])
    for lookup in file.of(ast.Subscript):
        if call_name(lookup.value) == "modules":
            yield from _literals(lookup.slice)


RULE = Rule(
    id="LAYER-1/module-identity",
    title="Runtime module checks depend on literal first-party import names",
    detector=Visitor(check),
    scope=PRODUCTION.but(
        include=("scripts/**", "agentflow_core/scripts/**"),
        exclude=("scripts/move_to_agentflow_core.py", "scripts/check_cold_imports.py"),
    ),
    fix="Compare module objects or derive names from the imported module's `__name__`.",
    example="agentflow_core/agents/discovery.py",
)
