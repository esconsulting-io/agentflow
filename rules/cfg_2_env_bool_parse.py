"""CFG-2/env-bool-parse: an environment value parsed as a boolean outside the one dialect in
agentflow_core/config/env_types.py."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# String methods that only normalise a raw value before it is compared.
_NORMALISERS = frozenset({"strip", "lower", "upper", "casefold", "lstrip", "rstrip"})
_TRUTHY_WORDS = frozenset({"1", "true", "yes", "on", "t", "y"})


def _is_env_read(node: ast.AST) -> bool:
    """``os.getenv(...)``, ``os.environ.get(...)``, ``os.environ[...]``, ``envvars.NAME.get()``, ``read_env(...)``."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _NORMALISERS:
        node = node.func.value
    if isinstance(node, ast.Subscript):
        value = node.value
        return isinstance(value, ast.Attribute) and value.attr == "environ"
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {"getenv", "read_env"}
    if not isinstance(func, ast.Attribute):
        return False
    owner = func.value
    if func.attr in {"getenv", "read_env"}:
        return True
    if func.attr in {"get", "require"}:
        if isinstance(owner, ast.Attribute) and owner.attr == "environ":
            return True
        return isinstance(owner, ast.Attribute) and isinstance(owner.value, ast.Name) and owner.value.id == "envvars"
    return False


def _string_constants(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value.strip().lower()}
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        return {
            element.value.strip().lower()
            for element in node.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        }
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"frozenset", "set"}:
        return set().union(*(_string_constants(arg) for arg in node.args))
    return set()


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "bool" and node.args and _is_env_read(node.args[0]):
            yield node.lineno, "bool(<environment read>)"
    for node in file.of(ast.Compare):
        operands = [node.left, *node.comparators]
        if any(_is_env_read(operand) for operand in operands) and any(
            _string_constants(operand) & _TRUTHY_WORDS for operand in operands
        ):
            yield node.lineno, "environment value compared with boolean words"


RULE = Rule(
    id="CFG-2/env-bool-parse",
    title="environment value parsed as a boolean outside agentflow_core/config/env_types.py",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=PRODUCTION.but(exclude=["agentflow_core/config/env_types.py"]),
    fix=(
        "Declare the flag once and use the one dialect: a `StrictEnvBool` field on `Settings` "
        "(`from config.env_types import StrictEnvBool`), or `env_bool(NAME, default=...)` "
        "from agentflow_core/config/env_types.py for "
        "a value read at call time. Unknown values raise instead of silently meaning false."
    ),
    example="agentflow_core/config/env_types.py:35",
    rationale=(
        "Each hand-written truthy set accepts a different spelling, and the ones that compare with `== 'true'` turn "
        "every typo into false, so a deployment can believe a switch is on while it is off."
    ),
)
