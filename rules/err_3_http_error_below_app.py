"""ERR-3/http-error-below-app: ``ApiError`` or ``HTTPException`` built outside the HTTP layer (``app/``)."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_HTTP_ERRORS = frozenset({"ApiError", "HTTPException"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        name = call_name(node.func)
        if name in _HTTP_ERRORS:
            yield node.lineno, f"{name}(...) outside app/"


RULE = Rule(
    id="ERR-3/http-error-below-app",
    title="HTTP error built below the app layer",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["agentflow_core/app/**", "main.py"]),
    fix=(
        "Raise a domain error (agentflow_core/domain_errors.py or the module's own error "
        "type) and map it to ApiError in "
        "an app/ endpoint or exception handler."
    ),
    example="agentflow_core/domain_errors.py:17",
    rationale="Services and framework code are reused by workers, CLIs and other transports that have no HTTP status.",
)
