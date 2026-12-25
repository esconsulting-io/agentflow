"""OBS-2/stdlib-logger: stdlib ``logging.getLogger`` outside agentflow_core/logging skips the
JSON + redaction pipeline."""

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
    title="stdlib logging.getLogger outside agentflow_core/logging",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["agentflow_core/logging/**", "agentflow_core/app/asgi.py"]),
    fix=(
        "Use `get_logger()` from agentflow_core.observability.enhanced_logger: a stdlib "
        "logger skips the JSON and redaction "
        "formatter. Only agentflow_core/logging (and the uvicorn access filter in "
        "agentflow_core/app/asgi.py) configures stdlib loggers."
    ),
    example="agentflow_core/bootstrap/database_registry.py:50",
)
