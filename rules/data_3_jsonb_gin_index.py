"""DATA-3/jsonb-gin-index: a GIN index over a whole JSONB column with no containment query declared for it."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def _is_jsonb(node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "JSONB") or (
        isinstance(node, ast.Name) and node.id == "JSONB"
    )


def _jsonb_columns(cls: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for statement in cls.body:
        if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        if isinstance(call.func, ast.Name) and call.func.id == "Column" and call.args and _is_jsonb(call.args[0]):
            names.update(target.id for target in statement.targets if isinstance(target, ast.Name))
    return names


def check(file: SourceFile):
    for cls in file.of(ast.ClassDef):
        jsonb = _jsonb_columns(cls)
        if not jsonb:
            continue
        for node in ast.walk(cls):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Index"):
                continue
            using = next((k.value for k in node.keywords if k.arg == "postgresql_using"), None)
            if not (isinstance(using, ast.Constant) and using.value == "gin"):
                continue
            columns = [a.value for a in node.args[1:] if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            for column in columns:
                if column in jsonb:
                    yield node.lineno, f"GIN index on JSONB column {cls.name}.{column}"


RULE = Rule(
    id="DATA-3/jsonb-gin-index",
    title="GIN index over a whole JSONB column",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Filter on a typed, indexed column instead. If a containment query (`col @> $1::jsonb`) really needs the "
        "index, build it with `postgresql_ops={col: 'jsonb_path_ops'}` and name that query in the waiver: "
        "`# allow[DATA-3/jsonb-gin-index:containment-query]: <file:line of the @> query>`."
    ),
    example="agentflow_core/database/migration_models.py:2898",
    rationale=(
        "A jsonb_ops GIN index stores every key and value of every row, so each insert pays for it, but the planner "
        "only uses it for @>, ?, ?| and ?& predicates. kb_documents.chunk_metadata carried one that no query used."
    ),
    waiver_cases={"containment-query": "a query filters the column with @> and names it in the waiver"},
)
