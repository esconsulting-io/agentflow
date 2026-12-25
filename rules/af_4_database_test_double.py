"""AF-4/database-test-double: a test replaces a canonical database binding at its definition."""

from __future__ import annotations

import ast

from rules.engine.api import TESTS, Rule, SourceFile, Visitor

_CANONICAL_BINDINGS = frozenset(
    {
        "agentflow_core.database.connection.get_async_session",
        "agentflow_core.database.connection.resolved_tenant_name",
    }
)
_PATCH_CALLS = frozenset({"patch", "setattr", "object"})


def check(file: SourceFile):
    aliases: dict[str, str] = {}
    for node in file.of(ast.Import):
        for alias in node.names:
            aliases[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
    for node in file.of(ast.ImportFrom):
        if node.module:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{name(node.value)}.{node.attr}"
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return ""

    found: set[tuple[int, str]] = set()
    for node in file.nodes:
        targets: list[str] = []
        if isinstance(node, ast.Call):
            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
            target = node.args[0] if node.args else keywords.get("target")
            attribute = node.args[1] if len(node.args) >= 2 else keywords.get("name", keywords.get("attribute"))
            if name(node.func).rsplit(".", 1)[-1] in _PATCH_CALLS and target is not None:
                targets.append(name(target))
                if attribute is not None:
                    targets.append(f"{name(target)}.{name(attribute)}")
        elif isinstance(node, ast.Assign):
            targets.extend(name(target) for target in node.targets if isinstance(target, ast.Attribute))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Attribute):
            targets.append(name(node.target))
        line = getattr(node, "lineno", 0)
        found.update((line, target) for target in targets if target in _CANONICAL_BINDINGS)
    for line, target in sorted(found):
        yield line, f"replaces {target}; patch the consuming module's {target.rsplit('.', 1)[-1]} binding"


RULE = Rule(
    id="AF-4/database-test-double",
    title="database test double installed at the definition",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=TESTS,
    fix=(
        "Patch the name where the module under test looks it up "
        "(`patch('agentflow_core.services.x.get_async_session', ...)`), not `agentflow_core.database.connection`."
    ),
    example="tests/fixtures/root_memory_checkpoint.py:69",
    rationale=(
        "Replacing the canonical binding leaks the double into every module imported while it is installed, so "
        "tests pass or fail depending on import order."
    ),
)
