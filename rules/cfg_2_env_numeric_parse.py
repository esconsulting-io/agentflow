"""CFG-2/env-numeric-parse: an environment value converted with bare ``int()``/``float()``, so it has no bounds."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, SourceFile, Visitor


def _is_env_read(node: ast.AST) -> bool:
    """``os.getenv(...)``, ``os.environ.get(...)``, ``os.environ[...]``, ``envvars.NAME.get()``, ``read_env(...)``."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "strip":
        node = node.func.value
    if isinstance(node, ast.BoolOp):
        return any(_is_env_read(value) for value in node.values)
    if isinstance(node, ast.Subscript):
        return isinstance(node.value, ast.Attribute) and node.value.attr == "environ"
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {"getenv", "read_env"}
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr in {"getenv", "read_env"}:
        return True
    owner = func.value
    if func.attr in {"get", "require"}:
        if isinstance(owner, ast.Attribute) and owner.attr == "environ":
            return True
        return isinstance(owner, ast.Attribute) and isinstance(owner.value, ast.Name) and owner.value.id == "envvars"
    return False


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in {"int", "float"}
            and node.args
            and _is_env_read(node.args[0])
        ):
            yield node.lineno, f"{node.func.id}(<environment read>)"


RULE = Rule(
    id="CFG-2/env-numeric-parse",
    title="environment value converted with bare int()/float(), without bounds",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    fix=(
        "Give the setting bounds: a `Settings` field with `Field(ge=..., le=...)` (and `allow_inf_nan=False` for "
        "floats), or in agentflow_core/config/settings.py `_int_env(NAME, default, ge=..., "
        "le=...)` / `_float_env(...)`. Model a "
        "limit where 0 means off as `int | None` (`_optional_positive_int_env`)."
    ),
    example="agentflow_core/config/settings.py:37",
    rationale=(
        "A bare int(os.getenv(...)) accepts negatives, zero and (for float) inf/nan, so a typo becomes a disabled "
        "limit or an instant timeout instead of a startup error."
    ),
)
