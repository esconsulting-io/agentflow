"""ORG-1/module-size: modules over 2,000 lines may only shrink (a metric ratchet on the line count)."""

from __future__ import annotations

from rules.engine.api import PRODUCTION, Finding, Rule, SourceFile, Visitor

MAX_MODULE_LINES = 2000


def check(file: SourceFile):
    if file.line_count > MAX_MODULE_LINES:
        yield Finding("", file.path, 1, f"module has {file.line_count} lines", value=file.line_count)


RULE = Rule(
    id="ORG-1/module-size",
    title=f"module longer than {MAX_MODULE_LINES} lines",
    mode="ratchet",
    detector=Visitor(check),
    metric=MAX_MODULE_LINES,
    # The ORM schema mirror grows with every table, column and index the migrations add, and the schema-drift gate
    # requires it to declare them all, so its size is not a design smell to ratchet.
    scope=PRODUCTION.but(exclude=["framework/database/migration_models.py"]),
    fix=(
        f"A module over {MAX_MODULE_LINES} lines may only shrink. Move a cohesive group of functions or classes into "
        "a sibling module instead of adding to this one."
    ),
    example="framework/knowledge/internals/concurrency.py:1",
)
