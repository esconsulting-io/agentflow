"""OBS-1/expected-error-level: expected conditions are not logged at ERROR.

A tool-argument validation failure is the model retrying, and a row that is already gone is tolerated by a method
that returns False. Neither caused a request to fail or needs an operator, so it belongs at WARNING or in a metric.
The event name says which kind of condition it is.
"""

from __future__ import annotations

import ast
import re

from rules._ast import ERROR_LEVELS, is_log_call
from rules.engine.api import Rule, SourceFile, Visitor

EXPECTED_EVENT = re.compile(r"(^|[._])(not_found|validation_failed)$")


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if not is_log_call(node.func, ERROR_LEVELS):
            continue
        for keyword in node.keywords:
            event = keyword.value.value if keyword.arg == "event" and isinstance(keyword.value, ast.Constant) else None
            if isinstance(event, str) and EXPECTED_EVENT.search(event):
                yield node.lineno, f"{ast.unparse(node.func)}(event={event!r})"


RULE = Rule(
    id="OBS-1/expected-error-level",
    title="expected condition (not_found / validation_failed) logged at ERROR",
    detector=Visitor(check),
    fix=(
        "ERROR means a request failed because of us or an operator must act. Log tolerated missing rows and bad model "
        'or client input at WARNING, and count recurring ones: `safe_increment("tool.parameter_validation_failed")`.'
    ),
    example="agentflow_core/tools/tool.py (validate_parameters)",
    rationale="Model retries and tolerated missing rows at ERROR dilute error-rate alerting, so real outages hide.",
)
