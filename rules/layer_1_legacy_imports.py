"""Keep temporary compatibility names out of Core and its callers in this checkout."""

import ast

from agentflow_core._legacy_names import EXACT, MOVED, PREFIXES
from rules._ast import call_name
from rules.engine.api import Rule, Scope, SourceFile, Visitor
from rules.engine.repo import ROOT
from scripts.check_migration_lock import LOCK_PATH, parse_lock
from scripts.move_to_agentflow_core import destination, resolved

_FROZEN = {f"agentflow_core/{path}" for path in parse_lock(LOCK_PATH.read_text())}


def check(file: SourceFile):
    if file.path in _FROZEN:
        return
    for node in file.of(ast.Import):
        for item in node.names:
            if destination(item.name) != item.name:
                yield item.lineno, f"Legacy import {item.name}"
    for node in file.of(ast.ImportFrom):
        if node.level or not node.module:
            continue
        if destination(node.module) != node.module:
            yield node.lineno, f"Legacy import {node.module}"
        else:
            for item in node.names:
                name = f"{node.module}.{item.name}"
                if name in EXACT:
                    yield item.lineno, f"Legacy import {name}"
    # Bare names like "agents" are data outside explicit import calls.
    explicit = {
        call.args[0]
        for call in file.of(ast.Call)
        if call.args and call_name(call.func) in {"import_module", "__import__"}
    }
    aliases = set()
    if file.path == "agentflow_core/_migration_imports.py":
        for statement in file.of(ast.Assign):
            if any(
                isinstance(target, ast.Name) and target.id in {"CORE_IMPORTS", "_PUBLIC"}
                for target in statement.targets
            ):
                aliases.update(ast.walk(statement.value))
    for node in file.of(ast.Constant):
        value = node.value
        if node in aliases or not isinstance(value, str) or value.partition(".")[0].partition(":")[0] not in MOVED:
            continue
        if (node in explicit and destination(value) != value) or resolved(value) != value:
            yield node.lineno, f"Legacy module path {value!r}"


RULE = Rule(
    id="LAYER-1/legacy-imports",
    title="Core uses a legacy import name",
    detector=Visitor(check),
    scope=Scope(
        include=("**",),
        exclude=(
            "examples/**",
            "rules/fixtures/**",
            "agentflow_core/_legacy_names.py",
            "main.py",
            *(f"{name}/__init__.py" for name in PREFIXES if (ROOT / name / "__init__.py").is_file()),
        ),
    ),
    waivers="none",
    fix="Use agentflow_core names. Run uv run python scripts/move_to_agentflow_core.py and review the changes.",
    example="agentflow_core/core_paths.py",
)
