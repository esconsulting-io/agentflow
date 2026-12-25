"""DATA-6/table: SQLAlchemy ``Table`` declared outside the model files."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def check(file: SourceFile):
    # `from sqlalchemy import Table [as T]` makes a bare `T(...)` a schema declaration.
    table_names = {
        alias.asname or alias.name
        for node in file.of(ast.ImportFrom)
        if (node.module or "").startswith("sqlalchemy")
        for alias in node.names
        if alias.name == "Table"
    }
    for node in file.of(ast.Call):
        func = node.func
        if (call_name(func) == "Table" and receiver(func) in {"sa", "sqlalchemy"}) or (
            isinstance(func, ast.Name) and func.id in table_names
        ):
            yield node.lineno, f"{ast.unparse(func)}(...)"


RULE = Rule(
    id="DATA-6/table",
    title="SQLAlchemy Table declared outside the model files",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(
        exclude=["agentflow_core/database/migration_models.py", "agentflow_core/database/sql_managed_schema.py"]
    ),
    fix=(
        "Declare the table once, as a mapped class in agentflow_core/database/migration_models.py (or in "
        "sql_managed_schema.py for SQL-managed tables), and import it from there."
    ),
    example="agentflow_core/database/sql_managed_schema.py:11",
)
