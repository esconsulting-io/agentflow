"""OBS-2/stdlib-logger: stdlib ``logging.getLogger`` outside framework/logging skips the JSON + redaction pipeline."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) == "getLogger" and receiver(node.func) in {"logging", ""}:
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="OBS-2/stdlib-logger",
    title="stdlib logging.getLogger outside framework/logging",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["framework/logging/**", "app/asgi.py"]),
    fix=(
        "Use `get_logger()` from framework.observability.enhanced_logger: a stdlib logger skips the JSON and redaction "
        "formatter. Only framework/logging (and the uvicorn access filter in app/asgi.py) configures stdlib loggers."
    ),
    example="framework/bootstrap/database_registry.py:50",
)
