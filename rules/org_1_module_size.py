"""ORG-1/module-size: production modules may contain at most 2,000 lines."""

from __future__ import annotations

from rules.engine.api import PRODUCTION, Finding, Rule, SourceFile, Visitor

MAX_MODULE_LINES = 2000


def check(file: SourceFile):
    if file.line_count > MAX_MODULE_LINES:
        yield Finding("", file.path, 1, f"module has {file.line_count} lines", value=file.line_count)


RULE = Rule(
    id="ORG-1/module-size",
    title=f"module longer than {MAX_MODULE_LINES} lines",
    mode="block",
    detector=Visitor(check),
    metric=MAX_MODULE_LINES,
    # The ORM schema mirror grows with every table, column and index the migrations add, and the schema-drift gate
    # requires it to declare them all.
    scope=PRODUCTION.but(exclude=["agentflow_core/database/migration_models.py"]),
    fix=(
        f"Keep modules at or below {MAX_MODULE_LINES} lines. Move a cohesive group of functions or classes into "
        "a sibling module."
    ),
    example="agentflow_core/utils/async_tasks.py:1",
)
