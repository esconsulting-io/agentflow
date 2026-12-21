"""AF-2/runtime-ddl: schema DDL or ``create_all``/``drop_all`` in application code (migrations own the schema)."""

from __future__ import annotations

import ast
import re

from rules._ast import docstring_nodes
from rules.engine.api import Rule, SourceFile, Visitor

_DDL = re.compile(
    r"\b(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:UNIQUE|UNLOGGED)\s+)?|ALTER\s+|DROP\s+|TRUNCATE\s+)"
    r"(?:TABLE|INDEX|SCHEMA|EXTENSION|TYPE|DOMAIN|COLLATION|SEQUENCE|TRIGGER|FUNCTION|PROCEDURE|VIEW|MATERIALIZED\s+VIEW)\b",
    re.IGNORECASE,
)


def check(file: SourceFile):
    docstrings = docstring_nodes(file.tree)
    found: set[tuple[int, str]] = set()
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in docstrings:
            match = _DDL.search(node.value)
            if match:
                found.add((node.lineno, f"runtime {match.group()}"))
    for node in file.of(ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"create_all", "drop_all"}:
            found.add((node.lineno, f"runtime {node.func.attr}"))
    yield from sorted(found)


RULE = Rule(
    id="AF-2/runtime-ddl",
    title="schema DDL at runtime",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    fix=(
        "Move schema DDL to migrations/versions/ and use the migrated schema at runtime; build indexes on hot tables "
        "with Alembic autocommit and CONCURRENTLY."
    ),
    example="agentflow_core/migrations/versions/0001_baseline_schema.py",
    rationale=(
        "A database-per-tenant schema has one owner, the migration chain. DDL issued by the application drifts "
        "tenants apart and takes locks on hot tables during requests."
    ),
)
