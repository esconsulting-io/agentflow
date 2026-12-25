"""OBS-1/log-and-reraise: an except block that logs at ERROR and then re-raises logs the exception twice."""

from __future__ import annotations

import ast

from rules._ast import ERROR_LEVELS, is_log_call
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for handler in file.of(ast.ExceptHandler):
        body = handler.body
        for index, statement in enumerate(body):
            is_log = (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Call)
                and is_log_call(statement.value.func, ERROR_LEVELS)
            )
            following = body[index + 1 : index + 3]
            if is_log and any(isinstance(item, ast.Raise) and item.exc is None for item in following):
                yield statement.lineno, "logs at ERROR, then bare raise"


RULE = Rule(
    id="OBS-1/log-and-reraise",
    title="except block logs at ERROR and re-raises",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Log an exception once, where it is handled. Code that re-raises adds context to the exception "
        "(`raise DomainError(...) from exc`, or `exc.add_note(...)`) instead of logging; the handler that finally "
        "catches it logs it with the traceback."
    ),
    example="agentflow_core/database/postgresql.py:724",
)
